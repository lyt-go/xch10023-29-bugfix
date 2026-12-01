"""接收端领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

接收端的“接单资格”由规则撤回凭证驱动：只要最近一张针对本端点的撤回凭证还没被
重新核验恢复，旧发布就不再是仍可落单的入口；重新核验只恢复接收端资格，旧发布
仍保持已撤回终态。
"""
from __future__ import annotations

import time
from typing import Any

from app.store import store
from app.services.base import BaseModuleService


class EndpointService(BaseModuleService):
    MODULE = "endpoint"
    ENTITY = "接收端"
    OPERATION_TERM = "核验接收端"
    ACTION_HOLD = None
    LIST_FIELDS = ["接收地址", "来源名称", "协议版本", "登记编号", "负责人", "生效版本", "附注"]
    REQUIRED_FIELDS = ["接收地址", "来源名称", "协议版本"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"核验接收端": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def latest_credit(entry_id: int) -> dict[str, Any] | None:
        rows = [
            row for row in store.rows("endpoint_credit")
            if int(row.get("端点记录", 0)) == int(entry_id)
        ]
        return max(rows, key=lambda row: int(row.get("id", 0)), default=None)

    def can_intake(self, entry_id: int) -> bool:
        credit = self.latest_credit(entry_id)
        return credit is None or credit.get("接单资格") == "已恢复"

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        return self._decorate(entry) if entry is not None else None

    def list_entries(self, **kwargs):
        items, total = super().list_entries(**kwargs)
        return [self._decorate(item) for item in items], total

    def _decorate(self, entry: dict[str, Any]) -> dict[str, Any]:
        rendered = dict(entry)
        credit = self.latest_credit(entry["id"])
        if credit is None:
            rendered["接单资格"] = "有效"
        else:
            rendered["接单资格"] = credit.get("接单资格")
            rendered["撤回凭证"] = credit.get("撤回凭证")
            rendered["失效发布编号"] = credit.get("发布编号")
            rendered["失效申请编号"] = credit.get("申请编号")
        released = [
            row for row in store.rows("rule_publication")
            if row.get("状态") == "已发布" and self._publication_endpoint(row) == entry["id"]
        ]
        rendered["生效发布"] = [row["发布编号"] for row in released]
        return rendered

    @staticmethod
    def _publication_endpoint(record: dict[str, Any]) -> int | None:
        rule = store.find(record.get("模块", ""), int(record.get("规则记录", 0)))
        try:
            return int(rule.get("目的端点")) if rule and rule.get("目的端点") else None
        except (TypeError, ValueError):
            return None

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        from app.dispatch_feature import accept_endpoint_intake

        with store.edit_many(self.MODULE, "endpoint_credit"):
            entry, message = self._run_action(entry_id, action)
            credit = self.latest_credit(entry_id) if entry is not None else None
            if credit is not None and action == "核验接收端":
                # 重新核验只恢复接收端自身的接单资格，不复活任何已撤回的发布。
                credit["接单资格"] = "已恢复"
                credit["恢复时刻"] = time.time()
            entry = self._decorate(entry) if entry is not None else None
        if entry is not None:
            # 接单入口与投递队列共用发布台账：端点已确认才让对应投递落成受理。
            accepted = accept_endpoint_intake(entry_id, entry)
            if accepted:
                message += f"，已受理 {accepted}"
        return entry, message

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"
