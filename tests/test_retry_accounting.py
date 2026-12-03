"""交错注入执行与发布失败，验证预算和诊断信息互不污染。"""

from datetime import timedelta

import pytest
from alembic import command
from sqlalchemy import text

from backend.db import utcnow
from backend.db.engine import alembic_config

DELAYS = (timedelta(0),)
BUSINESS = {"kind": "invalid_json", "code": "INVALID_JSON", "message": "JSON 不合法"}
INFRA = {"kind": "network", "code": "PROVIDER_NETWORK", "message": "连接中断"}


def new_run(db):
    run, _ = db.create_agent_run("dist-1", "u-a", "chat", "retry-accounting", {})
    box = db.find_pending_outbox_jobs()[0]
    db.mark_outbox_dispatched(box["id"])
    claim(db, run["id"])
    return run["id"]


def claim(db, run_id):
    assert db.claim_chat_turn(run_id, "worker", utcnow() + timedelta(minutes=5)) is not None


def boxes(db, run_id):
    return db.run_trace("dist-1", run_id)["outbox"]


def test_publish_failures_do_not_spend_business_budget(db):
    run_id = new_run(db)
    ids = set()
    for failure in range(1, 3):
        assert db.schedule_retry(run_id, BUSINESS, DELAYS, lease_owner="worker") == "retry"
        box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
        assert box["id"] not in ids
        ids.add(box["id"])
        assert box["attempts"] == 0 and box["max_attempts"] == 3
        assert box["last_error_json"] is None
        for _ in range(2):
            db.mark_outbox_retry(box["id"], "broker 不可用")
        run = db.find_agent_run_by_id(run_id)
        assert run["execution_failures"] == failure
        assert run["infrastructure_attempts"] == 0
        assert run["error_json"] == BUSINESS
        assert run["status"] == "queued"
        db.mark_outbox_dispatched(box["id"])
        claim(db, run_id)
    assert db.schedule_retry(run_id, BUSINESS, DELAYS, lease_owner="worker") == "dead_letter"
    assert db.list_dead_letter_jobs(run_id)[0]["attempts"] == 3
    assert db.list_dead_letter_jobs(run_id)[0]["error_json"]["code"] == "INVALID_JSON"
    assert all(row["last_error_json"] == {"message": "broker 不可用"} for row in boxes(db, run_id)[1:])


def test_infrastructure_backoff_survives_publish_business_and_worker_loss(db, monkeypatch):
    caps = []

    def uniform(_low, high):
        caps.append(high)
        return 0.05

    monkeypatch.setattr("backend.db.database.queue.random.uniform", uniform)
    run_id = new_run(db)
    for expected in (1, 2):
        assert db.schedule_retry(run_id, INFRA, DELAYS, lease_owner="worker", spend_attempt=False) == "retry"
        box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
        db.mark_outbox_retry(box["id"], "发布失败")
        assert db.record_worker_loss_redelivery(run_id)[0] == "continue"
        run = db.find_agent_run_by_id(run_id)
        assert run["infrastructure_attempts"] == expected
        assert run["worker_loss_redeliveries"] == expected
        assert run["error_json"]["code"] == "PROVIDER_NETWORK"
        db.mark_outbox_dispatched(box["id"])
        claim(db, run_id)
    assert caps == [1.0, 2.0]
    assert db.find_agent_run_by_id(run_id)["execution_failures"] == 0


def test_publish_exhaustion_preserves_execution_error_in_event_ledger(db):
    run_id = new_run(db)
    assert db.schedule_retry(run_id, BUSINESS, DELAYS, lease_owner="worker") == "retry"
    box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
    for _ in range(3):
        db.mark_outbox_retry(box["id"], "发布失败")
    assert db.find_agent_run_by_id(run_id)["execution_failures"] == 1
    letters = db.list_dead_letter_jobs(run_id)
    assert len(letters) == 1 and letters[0]["attempts"] == 3
    assert letters[0]["error_json"]["message"] == "发布失败"
    events = db.run_trace("dist-1", run_id)["events"]
    retry = next(row for row in events if row["event_type"] == "run.retry_scheduled")
    assert retry["payload_json"]["error"] == BUSINESS
    assert db.mark_outbox_retry(box["id"], "重复发布失败") == (None, [])


def test_migration_recovers_budget_from_events_instead_of_mixed_outbox(db):
    run_id = new_run(db)
    assert db.schedule_retry(run_id, BUSINESS, DELAYS, lease_owner="worker") == "retry"
    box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
    db.mark_outbox_dispatched(box["id"])
    claim(db, run_id)
    assert db.schedule_retry(run_id, INFRA, DELAYS, lease_owner="worker", spend_attempt=False) == "retry"
    box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
    cfg = alembic_config()
    with db.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0030")
        conn.execute(text("""
            UPDATE outbox_jobs SET attempts = 9, max_attempts = 3,
                last_error_json = '{"worker_loss_redeliveries": 2}'::jsonb
            WHERE id = :id
        """), {"id": box["id"]})
        command.upgrade(cfg, "head")
    run = db.find_agent_run_by_id(run_id)
    assert run["execution_failures"] == 1
    assert run["infrastructure_attempts"] == 1
    assert run["worker_loss_redeliveries"] == 2
    migrated = next(row for row in boxes(db, run_id) if row["id"] == box["id"])
    assert migrated["attempts"] == 0 and migrated["max_attempts"] == 3
    assert migrated["last_error_json"] is None
    with db.engine.connect() as conn:
        default = conn.execute(text("""
            SELECT column_default FROM information_schema.columns
            WHERE table_name = 'outbox_jobs' AND column_name = 'max_attempts'
        """)).scalar_one()
    assert default == "3"


@pytest.mark.parametrize("modes", [(True, True, True), (False, False, False), (True, False, True), (False, True, False)])
def test_execution_stops_on_third_failure_even_when_kind_changes(db, modes):
    run_id = new_run(db)
    for index, business in enumerate(modes):
        result = db.schedule_retry(
            run_id, BUSINESS if business else INFRA, DELAYS,
            lease_owner="worker", spend_attempt=business, delay=timedelta(0),
        )
        if index < 2:
            assert result == "retry"
            box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
            db.mark_outbox_dispatched(box["id"])
            claim(db, run_id)
        else:
            assert result == "dead_letter"
    run = db.find_agent_run_by_id(run_id)
    assert run["status"] == "failed"
    assert run["execution_failures"] + run["infrastructure_attempts"] == 3
    assert db.list_dead_letter_jobs(run_id)[0]["attempts"] == 3


def test_normal_resumptions_do_not_consume_lease_failure_budget(db):
    from sqlalchemy import text

    run_id = new_run(db)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE agent_runs SET attempts=20 WHERE id=:id"), {"id": run_id})
    for index in range(3):
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE agent_runs SET lease_expires_at=:expired WHERE id=:id"), {
                "expired": utcnow() - timedelta(seconds=1), "id": run_id,
            })
        _, terminal = db.sweep_expired_leases()
        if index < 2:
            assert not terminal
            box = next(row for row in boxes(db, run_id) if row["status"] == "pending")
            db.mark_outbox_dispatched(box["id"])
            claim(db, run_id)
        else:
            assert terminal == [run_id]
    assert db.find_agent_run_by_id(run_id)["infrastructure_attempts"] == 3
    assert db.list_dead_letter_jobs(run_id)[0]["attempts"] == 3
