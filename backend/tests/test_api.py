"""Verify the same contracts served by uvicorn, using an isolated registry and queue."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.dispatch_feature import (
    Delivery,
    Lease,
    Receipt,
    Settlement,
    acknowledge,
    claim,
    enqueue,
    history,
    jobs,
    settle,
)
from app.intake_fields import PAYLOADS
from app.services import service_for
from app.services.errors import ActionConflict
from app.store import Store, store
from fastapi import HTTPException
from pydantic import ValidationError


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"DISPATCH_DB": str(Path(temp) / "deliveries.db")})
        )

    def test_acknowledgement_and_replay(self):
        delivery = Delivery(reference="example", message="检查回执")
        original = enqueue(delivery)
        lease = claim(Lease(worker="one"))
        self.assertEqual(lease["id"], original["id"])
        with self.assertRaises(HTTPException) as error:
            acknowledge(original["id"], Receipt(token="stale"))
        self.assertEqual(error.exception.status_code, 409)
        accepted = acknowledge(original["id"], Receipt(token=lease["token"]))
        self.assertEqual(accepted["state"], "已受理待办结")
        # 受理不等于交付：重复确认读回同一个受理终态。
        self.assertEqual(
            acknowledge(original["id"], Receipt(token=lease["token"]))["state"],
            "已受理待办结",
        )
        self.assertEqual(enqueue(delivery)["state"], "已受理待办结")
        self.assertEqual(len(jobs()), 1)
        self.assertEqual(
            settle(original["id"], Settlement(note="已送达目的端点"))["state"], "已办结"
        )

    def test_field_contracts_match_openapi(self):
        for key, model in PAYLOADS.items():
            with self.subTest(key=key):
                schema = model.model_json_schema()
                values = {field: "记录" for field in schema["required"]}
                self.assertEqual(
                    model(**values).model_dump(by_alias=True, exclude_none=True), values
                )
                with self.assertRaises(ValidationError):
                    model(**(values | {"未知字段": "无效"}))
                with self.assertRaises(ValidationError):
                    model()


class RulePublicationTests(unittest.TestCase):
    """规则发布/撤回的终态、撤回凭证与接收端接单资格。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3"),
                    "DISPATCH_DB": str(Path(temp) / "deliveries.db"),
                },
            )
        )
        self.store = Store()
        self.enterContext(patch("app.store.store", self.store))
        self.enterContext(patch("app.services.base.store", self.store))
        self.enterContext(patch("app.services.endpoint.store", self.store))
        self.enterContext(patch("app.services.publication.store", self.store))
        self.enterContext(patch("app.dispatch_feature.store", self.store))
        self.route = service_for("route")
        self.endpoint = service_for("endpoint")

    def make_rule(self, endpoint="3", category="订单"):
        entry, missing = self.route.create_entry({
            "消息类别": category,
            "目的端点": endpoint,
            "匹配顺序": "1",
            "登记编号": f"ROUT-{category}",
        })
        self.assertEqual(missing, [])
        return entry

    def test_late_publication_cannot_revive_revoked_rule(self):
        rule = self.make_rule()
        published, message = self.route.run_action(rule["id"], "发布规则")
        self.assertIn(published["发布编号"], message)
        application = published["申请编号"]
        revoked, message = self.route.run_action(rule["id"], "撤回记录")
        self.assertEqual(revoked["status"], "已撤回")
        self.assertIn(revoked["撤回凭证"], message)
        self.assertEqual(revoked["申请编号"], application)

        # 迟到的旧发布重试：不能把已撤回规则重新推进确认。
        with self.assertRaises(ActionConflict):
            self.route.run_action(rule["id"], "发布规则")
        # 同一申请的重试撤回：读回原撤回凭证，终态不变。
        replay, message = self.route.run_action(rule["id"], "撤回记录")
        self.assertEqual(replay["撤回凭证"], revoked["撤回凭证"])
        self.assertEqual(replay["status"], "已撤回")

    def test_revoke_before_publication_is_conflict(self):
        rule = self.make_rule(category="退款")
        with self.assertRaises(ActionConflict):
            self.route.run_action(rule["id"], "撤回记录")

    def test_endpoint_gets_revocation_credential_and_can_reverify(self):
        rule = self.make_rule()
        rule = self.route.run_action(rule["id"], "发布规则")[0]
        revoked = self.route.run_action(rule["id"], "撤回记录")[0]
        endpoint = self.endpoint.get_entry(3)
        self.assertEqual(endpoint["接单资格"], "已失效")
        self.assertEqual(endpoint["撤回凭证"], revoked["撤回凭证"])
        # 失效期间不能再用目的端点发布新规则。
        other = self.make_rule(category="售后")
        with self.assertRaises(ActionConflict):
            self.route.run_action(other["id"], "发布规则")
        # 重新核验只恢复接收端资格，不复活旧发布。
        restored = self.endpoint.run_action(3, "核验接收端")[0]
        self.assertEqual(restored["接单资格"], "已恢复")
        self.assertEqual(restored["失效发布编号"], rule["发布编号"])
        self.assertEqual(restored["撤回凭证"], revoked["撤回凭证"])
        with self.assertRaises(ActionConflict):
            self.route.run_action(rule["id"], "发布规则")
        # 资格恢复后，新的规则申请可以正常发布。
        fresh = self.make_rule(category="售后")
        self.assertEqual(self.route.run_action(fresh["id"], "发布规则")[0]["status"], "已确认")

    def test_reopen_creates_identifiable_new_application(self):
        rule = self.make_rule()
        rule = self.route.run_action(rule["id"], "发布规则")[0]
        self.route.run_action(rule["id"], "撤回记录")
        self.endpoint.run_action(3, "核验接收端")
        reopened, message = self.route.reopen(rule["id"], {
            "消息类别": "订单",
            "目的端点": "3",
            "匹配顺序": "1",
            "登记编号": "ROUT-订单-重开",
        })
        self.assertNotEqual(reopened["id"], rule["id"])
        self.assertNotEqual(reopened["申请编号"], rule["申请编号"])
        self.assertNotEqual(reopened["发布编号"], rule["发布编号"])
        self.assertEqual(reopened["status"], "已确认")
        self.assertIn("已发布", message)
        # 旧规则保持终态，不会被重新启用。
        old = self.route.get_entry(rule["id"])
        self.assertEqual(old["status"], "已撤回")
        self.assertEqual(old["发布状态"], "已被替代")

    def test_reopen_before_endpoint_recovers_waits_for_publication(self):
        rule = self.make_rule()
        rule = self.route.run_action(rule["id"], "发布规则")[0]
        self.route.run_action(rule["id"], "撤回记录")
        # 端点尚未恢复时，重开只登记一份可辨认的新申请，不能把旧端点当成可落单。
        pending, message = self.route.reopen(rule["id"], {
            "消息类别": "订单", "目的端点": "3", "匹配顺序": "1",
        })
        self.assertNotEqual(pending["申请编号"], rule["申请编号"])
        self.assertEqual(pending["status"], "草稿")
        self.assertIn("待核对后生效", message)
        old = self.route.get_entry(rule["id"])
        self.assertEqual(old["发布状态"], "已撤回")
        with self.assertRaises(ActionConflict):
            self.route.run_action(rule["id"], "发布规则")
        # 未生效的新申请也不能直接接单。
        from app.dispatch_feature import Delivery, enqueue
        from fastapi import HTTPException

        with self.assertRaises(HTTPException) as error:
            enqueue(Delivery(reference="P1", message="x", publication=pending["发布编号"]))
        self.assertEqual(error.exception.status_code, 409)
        # 重新核验接收端后，对这份新申请执行发布即可生效。
        self.endpoint.run_action(3, "核验接收端")
        published = self.route.run_action(pending["id"], "发布规则")[0]
        self.assertEqual(published["status"], "已确认")
        self.assertEqual(published["申请编号"], pending["申请编号"])
        self.assertNotEqual(published["发布编号"], rule["发布编号"])
        # 新发布生效后，同一份新申请的重试读回原发布，不会改变已查到的终态。
        retried = self.route.run_action(pending["id"], "发布规则")[0]
        self.assertEqual(retried["发布编号"], published["发布编号"])
        self.assertEqual(self.route.get_entry(rule["id"])["发布状态"], "已撤回")

    def test_publication_requires_confirmed_endpoint(self):
        rule = self.make_rule(endpoint="2")
        with self.assertRaises(ActionConflict):
            self.route.run_action(rule["id"], "发布规则")


class RevocationDeliveryTests(unittest.TestCase):
    """R29/P29/E29：撤回生效后旧发布不能接新单，已受理的 P29 有可查去向。"""

    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "WORKBENCH_DB": str(Path(temp) / "workbench.sqlite3"),
                    "DISPATCH_DB": str(Path(temp) / "deliveries.db"),
                },
            )
        )
        self.store = Store()
        self.enterContext(patch("app.store.store", self.store))
        self.enterContext(patch("app.services.base.store", self.store))
        self.enterContext(patch("app.services.endpoint.store", self.store))
        self.enterContext(patch("app.services.publication.store", self.store))
        self.enterContext(patch("app.dispatch_feature.store", self.store))
        self.route = service_for("route")
        self.endpoint = service_for("endpoint")
        # 接收端 1 先核验为已确认，才具备按规则接单的资格。
        self.endpoint.run_action(1, "核验接收端")
        rule, _ = self.route.create_entry({
            "消息类别": "订单", "目的端点": "1", "匹配顺序": "1",
            "登记编号": "ROUT-订单",
        })
        self.rule = self.route.run_action(rule["id"], "发布规则")[0]
        self.publish = self.rule["发布编号"]

    def test_revoked_publication_cannot_intake_new_reference(self):
        self.route.run_action(self.rule["id"], "撤回记录")
        with self.assertRaises(HTTPException) as error:
            enqueue(Delivery(reference="P30", message="新单", publication=self.publish))
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn("撤回凭证", str(error.exception.detail))

    def test_unknown_publication_is_rejected(self):
        with self.assertRaises(HTTPException) as error:
            enqueue(Delivery(reference="P30", message="新单", publication="PUBL-999"))
        self.assertEqual(error.exception.status_code, 404)

    def test_conflicting_claim_after_revocation_keeps_accepted_record(self):
        # R29 送达 P29，E29 接单受理但未开始交付。
        enqueue(Delivery(reference="P29", message="订单", publication=self.publish))
        received = self.endpoint.run_action(1, "核验接收端")[1]
        self.assertIn("P29", received)
        accepted = [job for job in jobs() if job["reference"] == "P29"][0]
        self.assertEqual(accepted["state"], "已受理待办结")

        # 值班人领取与管理员撤回交错：撤回先落，领取被拒绝。
        self.route.run_action(self.rule["id"], "撤回记录")
        with self.assertRaises(HTTPException):
            claim(Lease(worker="值班人"))

        # 已受理的 P29 仍有可查的办结/后续办理责任。
        record = [job for job in jobs() if job["reference"] == "P29"][0]
        self.assertEqual(record["state"], "已受理待办结")
        with self.assertRaises(HTTPException):
            settle(record["id"], Settlement(note="旧发布已撤回，不能按旧受理交付"))
        settled = settle(record["id"], Settlement(note="登记中止并转人工跟进", outcome="已中止"))
        self.assertEqual(settled["state"], "已中止")

        # 旧发布不能接新单；历史投递仍能读到当时真实送达的端点。
        with self.assertRaises(HTTPException):
            enqueue(Delivery(reference="P30", message="新单", publication=self.publish))
        record = history("P29")
        self.assertEqual(record["endpoint"], "1")
        self.assertEqual(record["publication"], self.publish)
        self.assertIsNotNone(record["revoked_by"])
        self.assertIn("受理", [event["event"] for event in record["events"]])

        # 明确重新发布：先重新核验接收端恢复资格，再发起可辨认的新申请。
        self.endpoint.run_action(1, "核验接收端")
        reopened, _ = self.route.reopen(self.rule["id"], {
            "消息类别": "订单", "目的端点": "1", "匹配顺序": "1",
            "登记编号": "ROUT-订单-重开",
        })
        self.assertNotEqual(reopened["发布编号"], self.publish)
        fresh = enqueue(Delivery(
            reference="P31", message="重开后的新单", publication=reopened["发布编号"],
        ))
        self.assertEqual(fresh["state"], "待领取")

    def test_claim_and_revoke_are_serialized(self):
        enqueue(Delivery(reference="P29", message="订单", publication=self.publish))
        # 撤回没有发生前，领取成功并拿到租约。
        lease = claim(Lease(worker="值班人"))
        self.assertEqual(lease["publication"], self.publish)
        # 撤回后同一租约确认被拒绝；投递留下撤回凭证。
        revoked = self.route.run_action(self.rule["id"], "撤回记录")[0]
        with self.assertRaises(HTTPException) as error:
            acknowledge(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(error.exception.status_code, 409)
        record = [job for job in jobs() if job["reference"] == "P29"][0]
        self.assertEqual(record["state"], "已撤回作废")
        self.assertEqual(record["credential"], revoked["撤回凭证"])
