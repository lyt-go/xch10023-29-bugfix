"""模块服务基类：共享查询、登记、动作和统计骨架，业务差异留在各模块文件。"""
from __future__ import annotations

from typing import Any

from app.store import store
from app.services import publication
from app.services.errors import ActionConflict
from app.services.gate import lock as action_lock

# 规则模块及其接收端模块：发布/撤回的动作语义由本基类按同一套台账处理。
RULE_MODULES = {"route", "retention"}


class BaseModuleService:
    MODULE = ""
    ENTITY = ""
    LIST_FIELDS: list[str] = []
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER: list[str] = []
    ACTION_RULES: dict[str, str] = {}
    NEGATIVE_ACTIONS: list[str] = []
    ACTION_HOLD = None

    # 规则模块的发布动作与撤回动作；非规则模块为 None。
    PUBLISH_ACTION: str | None = None
    REVOKE_ACTION: str | None = None
    # 规则绑定的接收端编号字段（仅转送规则的“目的端点”参与接单核验）。
    ENDPOINT_FIELD: str | None = None

    def list_entries(
        self,
        *,
        filters: dict[str, str] | None = None,
        keyword: str | None = None,
        status: str | None = None,
        page: int = 1,
        size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [
                    row for row in rows
                    if expected.casefold() in str(row.get(field, "")).casefold()
                ]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [row for row in rows if keyword.casefold() in str(row.get(field, "")).casefold()]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        items = rows[start:start + size]
        if self.MODULE in RULE_MODULES:
            # 列表与详情读同一份发布/撤回台账，撤回后不再显示为可接单。
            items = [self._decorate(row) for row in items]
        return items, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is not None and self.MODULE in RULE_MODULES:
            return self._decorate(entry)
        return entry

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        with store.edit(self.MODULE):
            return self._create_entry(values)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if self.MODULE in RULE_MODULES:
            return self._run_rule_action(entry_id, action)
        with store.edit(self.MODULE):
            return self._run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        hold = self.ACTION_HOLD
        if hold and action == hold['action']:
            field = hold['match_field']
            if not entry.get(field):
                return None, f"缺少{field}，无法核验"
            if any(row.get(field) == entry[field] and row['status'] == hold['source_status']
                   for row in store.rows(hold['source'])):
                return None, hold['message']
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    # ------------------------------------------------------------------
    # 规则发布 / 撤回：同一次申请的终态只写一次，后续重试读回原结果。
    # ------------------------------------------------------------------
    def _run_rule_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 与投递领取/受理共用互斥锁：撤回一旦生效，旧发布就不能再推进确认。
        with action_lock(), store.edit_many(
            self.MODULE, publication.PUBLICATION_LEDGER,
            publication.REVOCATION_LEDGER, "endpoint_credit",
        ):
            entry = store.find(self.MODULE, entry_id)
            if entry is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if action == self.PUBLISH_ACTION:
                return self._publish(entry)
            if action == self.REVOKE_ACTION:
                return self._revoke(entry)
            if action not in self.ACTION_RULES:
                return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
            target = self.ACTION_RULES[action]
            latest = publication.latest_publication(entry_id)
            if latest and latest.get("状态") in publication.TERMINAL_STATES:
                raise ActionConflict(
                    f"{self.ENTITY} {entry_id} 的发布已{latest['状态']}，"
                    f"不能再用动作「{action}」改变终态"
                )
            entry["status"] = target
            entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
            entry["abnormal"] = action in self.NEGATIVE_ACTIONS
            return self._decorate(entry), f"{self.ENTITY}已{action}"

    def _endpoint_ready(self, entry: dict[str, Any]) -> tuple[bool, str]:
        """发布前核对目的端点：必须已核验为已确认，且没有未恢复的失效凭证。"""
        if not self.ENDPOINT_FIELD:
            return True, ""
        endpoint_id = entry.get(self.ENDPOINT_FIELD)
        if not endpoint_id:
            return False, f"缺少{self.ENDPOINT_FIELD}，无法核对接收端"
        try:
            endpoint_id = int(endpoint_id)
        except (TypeError, ValueError):
            return True, ""
        endpoint = store.find("endpoint", endpoint_id)
        if endpoint is None:
            return False, f"接收端 {endpoint_id} 不存在"
        from app.services import service_for

        endpoint_service = service_for("endpoint")
        if endpoint.get("status") != "已确认":
            return False, f"接收端 {endpoint_id} 尚未核验为已确认，不能发布接单"
        if not endpoint_service.can_intake(endpoint_id):
            return False, (
                f"接收端 {endpoint_id} 因规则撤回失去接单资格，需先重新核验接收端"
            )
        return True, ""

    def _publish(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        latest = publication.latest_publication(entry["id"])
        if latest and latest.get("状态") in publication.TERMINAL_STATES:
            raise ActionConflict(
                f"{self.ENTITY} {entry['id']} 的发布 {latest['发布编号']} "
                f"{latest['状态']}，旧发布不能重新启用；管理员重开请发起新的重新发布"
            )
        return self._publish_ready(entry)

    def _publish_ready(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """把规则当前申请推进为已发布；已有有效发布时幂等读回。"""
        latest = publication.latest_publication(entry["id"])
        if latest and latest.get("状态") == publication.STATUS_ACTIVE:
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            return self._decorate(entry), (
                f"{self.ENTITY}已发布（发布 {latest['发布编号']}，申请 "
                f"{latest['申请编号']}，重复请求返回原结果）"
            )
        ready, reason = self._endpoint_ready(entry)
        if not ready:
            raise ActionConflict(reason)
        if latest and latest.get("状态") == publication.STATUS_PENDING:
            latest["状态"] = publication.STATUS_ACTIVE
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["发布编号"] = latest["发布编号"]
            entry["申请编号"] = latest["申请编号"]
            return self._decorate(entry), (
                f"{self.ENTITY}已发布（发布 {latest['发布编号']}，申请 {latest['申请编号']}）"
            )
        ledger = store.rows(publication.PUBLICATION_LEDGER)
        pub_id = max((int(row.get("id", 0)) for row in ledger), default=0) + 1
        digest = publication.application_digest(
            {field: entry.get(field) for field in self.LIST_FIELDS}
        )
        record = {
            "id": pub_id,
            "发布编号": publication.next_number(ledger, "发布编号", "PUBL"),
            "申请编号": publication.next_number(ledger, "申请编号", "REQA"),
            "规则记录": entry["id"],
            "规则登记编号": entry.get("登记编号"),
            "模块": self.MODULE,
            "申请摘要": digest,
            "状态": publication.STATUS_ACTIVE,
            "发布动作": self.PUBLISH_ACTION,
        }
        ledger.append(record)
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["发布编号"] = record["发布编号"]
        entry["申请编号"] = record["申请编号"]
        return self._decorate(entry), (
            f"{self.ENTITY}已发布（发布 {record['发布编号']}，申请 {record['申请编号']}）"
        )

    def _revoke(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        latest = publication.latest_publication(entry["id"])
        if latest is None:
            raise ActionConflict(f"{self.ENTITY} {entry['id']} 尚未发布，没有可撤回的发布")
        existing = publication.revocation_credential(latest["发布编号"])
        if existing is not None:
            entry["status"] = "已撤回"
            entry["pending"] = False
            entry["abnormal"] = True
            return self._decorate(entry), (
                f"{self.ENTITY}已撤回（发布 {latest['发布编号']}，撤回凭证 "
                f"{existing['撤回凭证']}，重复请求返回原结果）"
            )
        if latest.get("状态") != publication.STATUS_ACTIVE:
            raise ActionConflict(
                f"发布 {latest['发布编号']} 已{latest['状态']}，没有可撤回的有效发布"
            )
        latest["状态"] = publication.STATUS_REVOKED
        revocations = store.rows(publication.REVOCATION_LEDGER)
        rev_id = max((int(row.get("id", 0)) for row in revocations), default=0) + 1
        credential = {
            "id": rev_id,
            "撤回凭证": publication.next_number(revocations, "撤回凭证", "REVK"),
            "发布编号": latest["发布编号"],
            "申请编号": latest["申请编号"],
            "规则记录": entry["id"],
            "模块": self.MODULE,
            "撤回动作": self.REVOKE_ACTION,
            "端点接单资格": "已失效",
        }
        revocations.append(credential)
        # 把撤回凭证交给接收端：旧的发布编号从此不能再被当作可落单的入口。
        endpoint_id = entry.get(self.ENDPOINT_FIELD or "")
        if endpoint_id:
            credits = store.rows("endpoint_credit")
            credits.append({
                "id": max((int(row.get("id", 0)) for row in credits), default=0) + 1,
                "端点记录": int(endpoint_id),
                "发布编号": latest["发布编号"],
                "申请编号": latest["申请编号"],
                "撤回凭证": credential["撤回凭证"],
                "接单资格": "已失效",
            })
        entry["status"] = "已撤回"
        entry["pending"] = False
        entry["abnormal"] = True
        return self._decorate(entry), (
            f"{self.ENTITY}已撤回（发布 {latest['发布编号']}，撤回凭证 "
            f"{credential['撤回凭证']}，接单资格已失效）"
        )

    def reopen(self, entry_id: int, values: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """管理员发起一份可辨认的重新发布：新的申请编号，旧发布保持终态。

        端点尚未恢复接单资格时，新申请先落在“待发布”，不会把旧端点当成仍可落单；
        核对并重新核验接收端后，再对这份新申请执行发布即可生效。
        """
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, f"缺少必填字段：{'、'.join(missing)}"
        with action_lock(), store.edit_many(
            self.MODULE, publication.PUBLICATION_LEDGER, "endpoint_credit",
        ):
            source = store.find(self.MODULE, entry_id)
            if source is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            latest = publication.latest_publication(entry_id)
            if latest is None or latest.get("状态") == publication.STATUS_ACTIVE:
                raise ActionConflict(
                    f"{self.ENTITY} {entry_id} 当前没有已撤回的发布，无需重新发布"
                )
            rows = store.rows(self.MODULE)
            new_entry = {
                "id": max((int(row.get("id", 0)) for row in rows), default=0) + 1,
            }
            new_entry.update({field: values.get(field) for field in self.LIST_FIELDS})
            new_entry["status"] = "草稿"
            new_entry["pending"] = True
            new_entry["abnormal"] = False
            for field in ("登记编号", "负责人", "生效版本", "附注"):
                if field in self.LIST_FIELDS and not new_entry.get(field):
                    new_entry[field] = source.get(field)
            rows.append(new_entry)
            ledger = store.rows(publication.PUBLICATION_LEDGER)
            pending = {
                "id": max((int(row.get("id", 0)) for row in ledger), default=0) + 1,
                "发布编号": publication.next_number(ledger, "发布编号", "PUBL"),
                "申请编号": publication.next_number(ledger, "申请编号", "REQA"),
                "规则记录": new_entry["id"],
                "规则登记编号": new_entry.get("登记编号"),
                "模块": self.MODULE,
                "申请摘要": publication.application_digest(
                    {field: new_entry.get(field) for field in self.LIST_FIELDS}
                ),
                "状态": publication.STATUS_PENDING,
                "发布动作": self.PUBLISH_ACTION,
                "重开自": entry_id,
            }
            ledger.append(pending)
            new_entry["申请编号"] = pending["申请编号"]
            try:
                published, message = self._publish_ready(new_entry)
            except ActionConflict as conflict:
                return self._decorate(new_entry), (
                    f"{self.ENTITY}重新发布申请 {pending['申请编号']} 已登记，"
                    f"待核对后生效：{conflict}"
                )
            # 新申请真正生效后，旧发布才标记为已被替代。
            latest["状态"] = publication.STATUS_REPLACED
            return published, message

    # ------------------------------------------------------------------
    def _decorate(self, entry: dict[str, Any]) -> dict[str, Any]:
        """规则记录附上当前发布/撤回台账，便于核对“处理的是哪次申请”。"""
        latest = publication.latest_publication(entry["id"])
        if latest is None:
            return entry
        rendered = dict(entry)
        rendered["发布编号"] = latest.get("发布编号")
        rendered["申请编号"] = latest.get("申请编号")
        rendered["发布状态"] = latest.get("状态")
        credential = publication.revocation_credential(latest.get("发布编号"))
        if credential is not None:
            rendered["撤回凭证"] = credential.get("撤回凭证")
        return rendered

    def domain_snapshot(self) -> dict[str, Any]:
        """返回本模块的状态统计与业务对象，供其他模块读取。"""
        rows = store.rows(self.MODULE)
        by_status = {
            status: sum(1 for row in rows if row.get("status") == status)
            for status in self.STATUS_ORDER
        }
        return {
            "module": self.MODULE,
            "entity": self.ENTITY,
            "artifact": f"{self.ENTITY}状态记录",
            "count": len(rows),
            "by_status": by_status,
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }
