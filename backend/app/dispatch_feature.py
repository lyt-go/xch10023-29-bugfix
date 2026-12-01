"""Durable handoff queue. Each acquisition and acknowledgement is a single transaction."""

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import publication
from app.services import gate
from app.store import store

router = APIRouter(prefix="/api/dispatch", tags=["投递"])


class Delivery(BaseModel):
    reference: str = Field(min_length=1, max_length=100, pattern=r"\S")
    message: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    # 发布编号把每次投递绑定到具体的规则申请；同一编号重复投递读回原记录。
    publication: str | None = Field(default=None, max_length=100, pattern=r"\S")


class Lease(BaseModel):
    worker: str = Field(min_length=1, max_length=100, pattern=r"\S")


class Receipt(BaseModel):
    token: str = Field(min_length=1, max_length=100)


class Settlement(BaseModel):
    note: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    outcome: str = Field(default="已办结", min_length=1, max_length=20, pattern=r"\S")


# 投递状态：P29 在撤回生效前被受理时，以“已受理待办结”留痕，不能静默消失。
STATE_WAITING = "待领取"
STATE_LEASED = "执行中"
STATE_ACCEPTED = "已受理待办结"
STATE_DONE = "已完成"
STATE_ABORTED = "已中止"
STATE_SETTLED = "已办结"
STATE_REVOKED = "已撤回作废"

SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    reference TEXT UNIQUE NOT NULL,
    message TEXT NOT NULL,
    worker TEXT,
    token TEXT,
    expires REAL,
    done INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT '待领取',
    publication TEXT,
    credential TEXT,
    accepted REAL,
    note TEXT,
    updated REAL
);
CREATE TABLE IF NOT EXISTS delivery_events (
    id INTEGER PRIMARY KEY,
    delivery_id INTEGER NOT NULL,
    at REAL NOT NULL,
    event TEXT NOT NULL,
    note TEXT,
    endpoint TEXT,
    publication TEXT
);
"""


@contextmanager
def database():
    path = Path(os.environ.get("DISPATCH_DB", "runtime/dispatch.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
        except BaseException as error:
            if isinstance(error, HTTPException):
                # 拒绝请求前写下的撤回凭证/中止记录必须保留，否则历史投递会丢失。
                conn.execute("COMMIT")
            else:
                conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.close()


def _migrate(conn):
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(deliveries)")}
    additions = {
        "state": "TEXT NOT NULL DEFAULT '待领取'",
        "publication": "TEXT",
        "credential": "TEXT",
        "accepted": "REAL",
        "note": "TEXT",
        "updated": "REAL",
    }
    for name, ddl in additions.items():
        if name not in columns:
            conn.execute(f"ALTER TABLE deliveries ADD COLUMN {name} {ddl}")
    conn.execute(
        "UPDATE deliveries SET state = CASE "
        "WHEN done=1 THEN '已完成' "
        "WHEN COALESCE(expires,0) > strftime('%s','now') THEN '执行中' "
        "ELSE '待领取' END WHERE state IS NULL OR state=''"
    )


def _event(conn, job_id, event, note=None, endpoint=None, publication=None):
    conn.execute(
        "INSERT INTO delivery_events(delivery_id, at, event, note, endpoint, publication) "
        "VALUES (?,?,?,?,?,?)",
        (job_id, time.time(), event, note, endpoint, publication),
    )


def _endpoint_for(publication_id):
    """发布编号 -> 规则绑定的目的端点记录；台账里查不到时返回 None。"""
    try:
        record = publication.require_publication(publication_id)
    except LookupError:
        return None
    return _rule_endpoint_of(record)


def _rule_endpoint_of(record):
    rule = store.find(record.get("模块", ""), int(record.get("规则记录", 0)))
    if rule is None:
        return None
    endpoint_id = rule.get("目的端点")
    return endpoint_id if endpoint_id not in (None, "") else None


def public(row):
    state = row["state"] or (
        STATE_DONE if row["done"]
        else STATE_LEASED if (row["expires"] or 0) > time.time()
        else STATE_WAITING
    )
    return dict(
        id=row["id"],
        reference=row["reference"],
        message=row["message"],
        state=state,
        worker=row["worker"],
        publication=row["publication"],
        credential=row["credential"],
        note=row["note"],
    )


def _credential(publication_id):
    return publication.revocation_credential(publication_id)


def _rule_endpoint(publication_id):
    """台账里规则记录直接保存的目的端点编号（字符串）。"""
    try:
        record = publication.require_publication(publication_id)
    except LookupError:
        return None
    endpoint = _rule_endpoint_of(record)
    return str(endpoint) if endpoint not in (None, "") else None


def _accept(conn, row, endpoint):
    """把一条待领取的投递记为“已受理待办结”，同一条只记一次。"""
    if row["state"] in (STATE_ACCEPTED, STATE_SETTLED, STATE_DONE, STATE_REVOKED):
        return row["state"]
    if row["state"] == STATE_WAITING:
        conn.execute(
            "UPDATE deliveries SET state=?, accepted=?, updated=? WHERE id=?",
            (STATE_ACCEPTED, time.time(), time.time(), row["id"]),
        )
        _event(conn, row["id"], "受理", note="已受理，尚未交付", endpoint=endpoint,
               publication=row["publication"])
        return STATE_ACCEPTED
    return row["state"]


def accept_endpoint_intake(entry_id: int, endpoint: dict):
    """接收端接单入口：端点已确认时，把它名下已送达的投递落成“已受理待办结”。

    与投递领取共用互斥锁和发布台账：撤回一旦生效，这里只会把投递标成中止，
    不会让旧发布继续接新单。
    """
    if endpoint.get("status") != "已确认":
        return []
    with gate.lock(), database() as conn:
        pending = conn.execute(
            "SELECT * FROM deliveries WHERE state=? AND publication IS NOT NULL",
            (STATE_WAITING,),
        ).fetchall()
        accepted, stopped = [], []
        for row in pending:
            if _rule_endpoint(row["publication"]) != str(entry_id):
                continue
            record = publication.require_publication(row["publication"])
            if record.get("状态") == publication.STATUS_PENDING:
                # 未生效的申请尚未送达，不能借接单入口直接落单。
                continue
            if record.get("状态") != publication.STATUS_ACTIVE:
                continue
            credential = _credential(row["publication"])
            if credential is not None:
                conn.execute(
                    "UPDATE deliveries SET state=?, credential=?, note=?, updated=? WHERE id=?",
                    (
                        STATE_REVOKED,
                        credential["撤回凭证"],
                        f"发布 {row['publication']} 已撤回，受理不成立",
                        time.time(),
                        row["id"],
                    ),
                )
                _event(conn, row["id"], "撤回作废", note="接单入口收到撤回凭证",
                       publication=row["publication"])
                stopped.append(row["reference"])
                continue
            _accept(conn, row, entry_id)
            accepted.append(row["reference"])
    return accepted


@router.post("/jobs")
def enqueue(item: Delivery):
    with gate.lock(), database() as conn:
        if item.publication:
            try:
                record = publication.require_publication(item.publication)
            except LookupError as error:
                raise HTTPException(404, str(error))
            credential = _credential(record["发布编号"])
            if record.get("状态") == publication.STATUS_PENDING:
                raise HTTPException(
                    409,
                    f"发布 {record['发布编号']} 尚未生效（申请 {record['申请编号']} 待发布），"
                    "不能用未生效的申请接单",
                )
            if record.get("状态") != publication.STATUS_ACTIVE or credential is not None:
                revoked = credential["撤回凭证"] if credential else record.get("状态")
                raise HTTPException(
                    409,
                    f"发布 {record['发布编号']} 已失效（撤回凭证 {revoked}），"
                    "不能用旧发布接新单",
                )
        else:
            record = None
            credential = None
        conn.execute(
            "INSERT INTO deliveries(reference,message,state,publication,updated) "
            "VALUES (?,?,?,?,?) ON CONFLICT(reference) DO NOTHING",
            (item.reference, item.message, STATE_WAITING, item.publication, time.time()),
        )
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
        ).fetchone()
        if row["message"] != item.message:
            raise HTTPException(409, "该业务编号已用于另一条消息")
        if row["publication"] != item.publication:
            if row["state"] != STATE_ABORTED:
                raise HTTPException(409, "该业务编号已用于另一条发布")
            # 中止只针对撤回前的那次受理；改挂到生效中的新发布属于后续办理。
            conn.execute(
                "UPDATE deliveries SET state=?, worker=NULL, token=NULL, expires=NULL, "
                "publication=?, note=NULL, updated=? WHERE id=?",
                (STATE_WAITING, item.publication, time.time(), row["id"]),
            )
            _event(conn, row["id"], "重新投递", note="按新发布继续办理",
                   publication=item.publication)
            row = conn.execute(
                "SELECT * FROM deliveries WHERE reference=?", (item.reference,)
            ).fetchone()
        return public(row)


@router.get("/jobs")
def jobs():
    with database() as conn:
        return [
            public(row)
            for row in conn.execute(
                "SELECT * FROM deliveries ORDER BY id DESC LIMIT 100"
            )
        ]


@router.get("/jobs/{reference}/history")
def history(reference: str):
    """查询历史投递：当时的发布、撤回凭证和真实送到的端点都保留。"""
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM deliveries WHERE reference=?", (reference,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        events = [
            dict(event)
            for event in conn.execute(
                "SELECT at, event, note, endpoint, publication FROM delivery_events "
                "WHERE delivery_id=? ORDER BY id",
                (row["id"],),
            )
        ]
        # 原始投递：第一条留下发布编号的事件；重新投递不会改写它。
        original = next(
            (event for event in events if event["publication"]), None
        )
        original_publication = (
            original["publication"] if original else row["publication"]
        )
        endpoint = next(
            (event["endpoint"] for event in events if event["endpoint"]), None
        ) or _endpoint_for(original_publication)
        credential = _credential(original_publication) if original_publication else None
        return dict(
            **public(row),
            endpoint=endpoint,
            endpoint_state="已失效" if credential else "有效",
            original_publication=original_publication,
            original_credential=credential["撤回凭证"] if credential else None,
            revoked_by=credential["撤回凭证"] if credential else None,
            events=events,
        )


@router.post("/claim")
def claim(item: Lease):
    with gate.lock(), database() as conn:
        now = time.time()
        candidates = conn.execute(
            "SELECT id, publication, state FROM deliveries "
            "WHERE done=0 AND state=? AND COALESCE(expires,0)<=? ORDER BY id",
            (STATE_WAITING, now),
        ).fetchall()
        stopped = []
        for row in candidates:
            credential = _credential(row["publication"]) if row["publication"] else None
            if credential is not None:
                # 撤回已生效：这条投递不能再交给任何人执行，记录后跳过。
                conn.execute(
                    "UPDATE deliveries SET state=?, credential=?, note=?, updated=? WHERE id=?",
                    (
                        STATE_REVOKED,
                        credential["撤回凭证"],
                        f"发布 {row['publication']} 已撤回，停止派发",
                        now,
                        row["id"],
                    ),
                )
                _event(conn, row["id"], "撤回作废",
                       note="撤回生效后不再派发", publication=row["publication"])
                stopped.append(row["id"])
                continue
            token = uuid4().hex
            conn.execute(
                "UPDATE deliveries SET worker=?,token=?,expires=?,state=?,updated=? WHERE id=?",
                (item.worker, token, now + 60, STATE_LEASED, now, row["id"]),
            )
            _event(
                conn, row["id"], "领取",
                note=f"{item.worker} 领取", endpoint=_endpoint_for(row["publication"]),
                publication=row["publication"],
            )
            return dict(
                id=row["id"], token=token, expires=now + 60,
                publication=row["publication"],
            )
        if stopped:
            raise HTTPException(409, "撤回已生效，旧发布下的投递不再派发")
        raise HTTPException(409, "暂时没有可领取的投递")


@router.post("/jobs/{job_id}/ack")
def acknowledge(job_id: int, receipt: Receipt):
    """确认受理：只记录“已受理”，真正交付要用 /settle 办结。"""
    with gate.lock(), database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        if row["token"] != receipt.token:
            raise HTTPException(409, "租约已失效，重新领取后确认")
        if row["state"] in (STATE_SETTLED, STATE_DONE, STATE_REVOKED, STATE_ACCEPTED):
            # 同一受理的重试读回已查到的终态，不再改变结果。
            return dict(id=job_id, state=row["state"])
        if not row["done"] and row["expires"] <= time.time():
            raise HTTPException(409, "租约已失效，重新领取后确认")
        credential = _credential(row["publication"]) if row["publication"] else None
        if credential is not None:
            conn.execute(
                "UPDATE deliveries SET done=1, state=?, credential=?, note=?, updated=? "
                "WHERE id=?",
                (
                    STATE_REVOKED,
                    credential["撤回凭证"],
                    f"发布 {row['publication']} 已撤回，受理不成立",
                    time.time(),
                    job_id,
                ),
            )
            _event(conn, job_id, "撤回作废", note="撤回生效，确认被拒绝",
                   publication=row["publication"])
            raise HTTPException(
                409,
                f"发布 {row['publication']} 已撤回（撤回凭证 {credential['撤回凭证']}），"
                "不能再确认受理",
            )
        conn.execute(
            "UPDATE deliveries SET state=?, accepted=?, updated=? WHERE id=?",
            (STATE_ACCEPTED, time.time(), time.time(), job_id),
        )
        endpoint = _endpoint_for(row["publication"]) if row["publication"] else None
        _event(conn, job_id, "受理", note="已受理，尚未交付", endpoint=endpoint,
               publication=row["publication"])
        return dict(id=job_id, state=STATE_ACCEPTED)


@router.post("/jobs/{job_id}/settle")
def settle(job_id: int, settlement: Settlement):
    """办结或后续办理：已受理的投递必须有可查的去向，不能停在领取状态。"""
    with gate.lock(), database() as conn:
        row = conn.execute("SELECT * FROM deliveries WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "投递不存在")
        if row["state"] in (STATE_SETTLED, STATE_ABORTED, STATE_REVOKED):
            # 同一办结请求的重试读回原终态，不再改变结果。
            return dict(id=job_id, state=row["state"])
        credential = _credential(row["publication"]) if row["publication"] else None
        if credential is not None and settlement.outcome != "已中止":
            raise HTTPException(
                409,
                f"发布 {row['publication']} 已撤回（撤回凭证 {credential['撤回凭证']}），"
                "旧受理不能继续办结",
            )
        if row["state"] not in (STATE_ACCEPTED, STATE_ABORTED, STATE_LEASED):
            raise HTTPException(409, f"投递当前状态为 {row['state']}，不能办结")
        state = STATE_SETTLED if settlement.outcome == "已办结" else STATE_ABORTED
        conn.execute(
            "UPDATE deliveries SET done=?, state=?, note=?, updated=? WHERE id=?",
            (1 if state == STATE_SETTLED else 0, state, settlement.note,
             time.time(), job_id),
        )
        _event(conn, job_id, settlement.outcome, note=settlement.note,
               endpoint=_endpoint_for(row["publication"]),
               publication=row["publication"])
        return dict(id=job_id, state=state)
