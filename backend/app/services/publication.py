"""规则申请的发布/撤回台账：记录哪次发布对应哪次规则申请，以及撤回凭证。

规则模块本身只保存业务字段和展示状态；一份规则申请的重试、撤回和重新发布
都在这里留下不可回退的终态，供接收端和投递端按编号核对。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from app.store import store

PUBLICATION_LEDGER = "rule_publication"
REVOCATION_LEDGER = "rule_revoke"

STATUS_PENDING = "待发布"
STATUS_ACTIVE = "已发布"
STATUS_REVOKED = "已撤回"
STATUS_REPLACED = "已被替代"

# 发布/撤回一旦进入终态，同一申请的重试只能读回原结果。
TERMINAL_STATES = {STATUS_REVOKED, STATUS_REPLACED}


def application_digest(values: dict[str, Any]) -> str:
    """按登记字段生成稳定的申请摘要，用来识别同一申请的重试。"""
    canonical = json.dumps(values, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def next_number(rows: list[dict[str, Any]], key: str, prefix: str) -> str:
    highest = max(
        (
            int(str(row.get(key, "")).split("-")[-1])
            for row in rows
            if str(row.get(key, "")).startswith(prefix + "-")
            and str(row.get(key, "")).split("-")[-1].isdigit()
        ),
        default=0,
    )
    return f"{prefix}-{highest + 1}"


def require_publication(pub_id: Any) -> dict[str, Any]:
    """按发布编号（或台账 id）取出发布记录。"""
    key = str(pub_id or "").strip()
    if not key:
        raise LookupError("缺少发布编号")
    rows = store.rows(PUBLICATION_LEDGER)
    for row in rows:
        if key in (str(row.get("发布编号", "")), str(row.get("id", ""))):
            return row
    raise LookupError(f"发布编号 {key} 不存在")


def active_publication(rule_record: int) -> dict[str, Any] | None:
    """规则当前可接单的发布；已被撤回或替代时返回 None。"""
    matches = [
        row
        for row in store.rows(PUBLICATION_LEDGER)
        if int(row.get("规则记录", 0)) == int(rule_record)
    ]
    matches.sort(key=lambda row: int(row.get("id", 0)))
    for row in reversed(matches):
        if row.get("状态") == STATUS_ACTIVE:
            return row
        if row.get("状态") in TERMINAL_STATES:
            return None
    return None


def application_terminal(rule_record: int) -> dict[str, Any] | None:
    """规则最近一次已进入终态的发布；用于判断旧申请是否已被撤回/替代。"""
    terminal = [row for row in revoked_publications(rule_record)]
    return max(terminal, key=lambda row: int(row.get("id", 0)), default=None)


def latest_publication(rule_record: int) -> dict[str, Any] | None:
    matches = [
        row
        for row in store.rows(PUBLICATION_LEDGER)
        if int(row.get("规则记录", 0)) == int(rule_record)
    ]
    return max(matches, key=lambda row: int(row.get("id", 0)), default=None)


def publication_by_application(application: str) -> dict[str, Any] | None:
    key = str(application or "").strip()
    if not key:
        return None
    for row in store.rows(PUBLICATION_LEDGER):
        if str(row.get("申请编号", "")) == key:
            return row
    return None


def revocation_credential(pub_id: Any) -> dict[str, Any] | None:
    """按发布编号/台账 id 找到生效的规则撤回凭证。"""
    key = str(pub_id or "").strip()
    for row in store.rows(REVOCATION_LEDGER):
        if key in (str(row.get("发布编号", "")), str(row.get("id", ""))):
            return row
    return None


def endpoint_credit(credential: str) -> dict[str, Any] | None:
    key = str(credential or "").strip()
    if not key:
        return None
    for row in store.rows("endpoint_credit"):
        if str(row.get("撤回凭证", "")) == key:
            return row
    return None


def revoked_publications(rule_record: int) -> list[dict[str, Any]]:
    return [
        row
        for row in store.rows(PUBLICATION_LEDGER)
        if int(row.get("规则记录", 0)) == int(rule_record)
        and row.get("状态") in TERMINAL_STATES
    ]
