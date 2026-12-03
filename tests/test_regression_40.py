"""记录 40：恢复后的座位、品牌别名、JOIN 放大、单行出图。"""

import json
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.db import utcnow
from backend.report.charts import chart_role, single_row_to_long
from backend.text2sql.sql_validator import validate


def test_resume_keeps_one_live_outbox_and_one_seat(make_db):
    db = make_db("resume-seat")
    db.upsert_distributor("org-1", "Org")
    db.upsert_user("u-1", "org-1", "User")
    parents = []
    for index in range(5):
        parent, _created = db.create_agent_run(
            "org-1", "u-1", "chat", f"resume-seat-{index}", {"message": "查一下"},
        )
        parents.append(parent["id"])
    pending = [job for job in db.find_pending_outbox_jobs() if job["payload_json"]["run_id"] in parents]
    assert len(pending) == 5
    for job in pending:
        assert db.mark_outbox_dispatched(job["id"]) is not None
        run_id = job["payload_json"]["run_id"]
        assert db.claim_chat_turn(run_id, "worker-a", utcnow() + timedelta(minutes=5)) is not None
        owner = db.find_agent_run_by_id(run_id)["lease_owner"]
        assert db.mark_waiting_for_tasks(run_id, lease_owner=owner) is not None
        assert db.requeue_waiting_tasks(run_id)["status"] == "queued"
    assert db.count_inflight(user_id="u-1") == 0
    with db.engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT payload_json->>'run_id' AS run_id, status FROM outbox_jobs "
            "WHERE job_type = 'execute_run' ORDER BY created_at, id"
        )).all()
    by_run: dict[str, list[str]] = {}
    for run_id, status in rows:
        by_run.setdefault(run_id, []).append(status)
    for run_id in parents:
        assert sorted(by_run[run_id]) == ["failed", "pending"]
    live = [job for job in db.find_pending_outbox_jobs() if job["payload_json"]["run_id"] in parents]
    assert len(live) == 5
    for job in live:
        assert db.mark_outbox_dispatched(job["id"]) is not None
    assert db.count_inflight(user_id="u-1") == 5


def test_a_run_cannot_hold_two_live_execute_messages(make_db):
    db = make_db("one-live-outbox")
    db.upsert_distributor("org-1", "Org")
    db.upsert_user("u-1", "org-1", "User")
    parent, _created = db.create_agent_run("org-1", "u-1", "chat", "one-live", {"message": "查一下"})
    run_id = parent["id"]
    with pytest.raises(IntegrityError), db.engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO outbox_jobs"
            " (id, job_type, payload_json, status, attempts, max_attempts,"
            "  next_attempt_at, created_at, dispatch_at)"
            " VALUES ('obx_extra', 'execute_run', CAST(:payload AS jsonb), 'pending',"
            " 0, 3, now(), now(), now())"
        ), {"payload": json.dumps({"run_id": run_id})})
    job = next(job for job in db.find_pending_outbox_jobs() if job["payload_json"]["run_id"] == run_id)
    assert db.mark_outbox_dispatched(job["id"]) is not None
    assert db.claim_chat_turn(run_id, "worker-a", utcnow() + timedelta(minutes=5)) is not None
    owner = db.find_agent_run_by_id(run_id)["lease_owner"]
    assert db.schedule_retry(
        run_id, {"kind": "network"}, (timedelta(seconds=30),),
        lease_owner=owner, spend_attempt=False,
    ) == "retry"
    with db.engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT status FROM outbox_jobs WHERE payload_json->>'run_id' = :run"
            " ORDER BY created_at, id"
        ), {"run": run_id}).all()
    assert [status for (status,) in rows] == ["failed", "pending"]


def test_chinese_aliases_resolve_and_unknown_names_do_not(make_db):
    db = make_db("aliases")
    names = {
        "Barilla": "百味来", "Kellogg's": "家乐氏", "Nestlé": "雀巢", "Oreo": "奥利奥",
        "Haribo": "哈瑞宝", "Ferrero": "费列罗", "Lindt": "瑞士莲", "Heinz": "亨氏",
        "Pringles": "品客", "Milka": "妙卡", "Evian": "依云", "Bonduelle": "博奈",
        "Maggi": "美极", "Activia": "碧悠", "Red Bull": "红牛",
    }
    for index, (name, alias) in enumerate(names.items()):
        brand_id = f"b-{index}"
        db.upsert_brand(brand_id, name)
        db.set_brand_aliases(brand_id, [alias])
        rows = db.auth_brand_candidates(alias)
        assert rows[0]["name"] == name
        assert rows[0]["score"] == 1.0
    assert db.auth_brand_candidates("火星公司") == []


def test_sum_of_header_amount_after_joining_lines_is_rejected():
    sql = (
        "SELECT SUM(po.total_amount) FROM purchase_orders po "
        "JOIN purchase_order_items i ON i.po_id = po.id GROUP BY i.category"
    )
    ok, message, _clean = validate(sql)
    assert not ok
    assert "放大" in message
    ok, message, clean = validate(
        "SELECT SUM(i.line_total) FROM purchase_orders po "
        "JOIN purchase_order_items i ON i.po_id = po.id"
    )
    assert ok and clean
    assert not message


def test_one_row_of_the_same_unit_becomes_a_bar_and_mixed_units_do_not():
    long_rows = single_row_to_long(
        ["purchase_amount", "sales_amount"],
        {"purchase_amount": 11990.17, "sales_amount": 2231.20},
    )
    assert long_rows == [
        {"name": "purchase_amount", "value": 11990.17},
        {"name": "sales_amount", "value": 2231.20},
    ]
    assert single_row_to_long(
        ["amount", "quantity"], {"amount": 10.0, "quantity": 3.0},
    ) is None
    assert chart_role("各品类采购金额", "各品类的箱数对比") == "bar_category"
