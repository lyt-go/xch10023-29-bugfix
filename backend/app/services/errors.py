"""领域动作冲突：动作在当前终态下不允许执行。"""


class ActionConflict(Exception):
    """请求与已有发布/撤回记录冲突，调用方应返回 HTTP 409。"""
