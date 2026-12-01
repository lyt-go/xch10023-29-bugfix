"""跨模块互斥：规则发布/撤回与投递受理必须在同一临界区里排序。

规则台账保存在工作台数据库、投递队列保存在 DISPATCH_DB，两者不在同一个
SQLite 事务里。用进程内可重入锁加文件锁把“撤回”和“领取/确认”串行化，
避免撤回与领取同时成功：先到的一方决定 P29 是“已受理待办结”还是“未受理已中止”。
文件锁按进程只取一次，嵌套调用复用同一把锁，避免同进程自锁。
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import threading

try:  # Windows 上开发时没有 fcntl，退化为进程内锁。
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

_lock = threading.RLock()
_depth = threading.local()


def _lock_path() -> Path:
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    return path.with_name(path.name + ".lock")


@contextmanager
def lock():
    with _lock:
        depth = getattr(_depth, "value", 0)
        handle = None
        if depth == 0:
            path = _lock_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_EX)
        _depth.value = depth + 1
        try:
            yield
        finally:
            _depth.value = depth
            if handle is not None:
                if fcntl is not None:
                    fcntl.flock(handle, fcntl.LOCK_UN)
                os.close(handle)
