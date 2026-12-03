"""统一决策、暂停所有权和持久化修复计数的开发契约。"""

from datetime import timedelta

import pytest
from sqlalchemy import text

from backend.db import utcnow
from backend.db.outcome import Outcome
from backend.llm.context import bind_call_context
from backend.resilience.decision import RecoveryContext, content_repair, decide


@pytest.mark.parametrize("kind,context,action", [
    ("network", RecoveryContext(), "requeue"),
    ("invalid_json", RecoveryContext(), "requeue"),
    ("unknown", RecoveryContext(), "fail"),
    ("network", RecoveryContext(remaining=0), "fail"),
    ("network", RecoveryContext(side_effect=True, uncertain=True), "manual_review"),
    ("budget", RecoveryContext(layer="optional", required=False), "fail"),
    ("unknown", RecoveryContext(layer="optional", required=False), "degrade"),
    ("network", RecoveryContext(layer="route", fallback_on=("provider",)), "fallback"),
    ("unknown", RecoveryContext(layer="route", fallback_on=("provider",)), "fail"),
    ("invalid_json", RecoveryContext(layer="repair"), "repair"),
    ("network", RecoveryContext(layer="repair"), "fail"),
])
def test_decision_contract(kind, context, action):
    assert decide({"kind": kind}, context).action == action


def active(db):
    run, _ = db.create_agent_run("dist-1", "u-a", "data", "recovery-contract", {})
    return db.claim_chat_turn(run["id"], "worker", utcnow() + timedelta(minutes=5))


@pytest.mark.parametrize("method", ["mark_waiting_for_tasks", "mark_waiting_for_user", "park_for_capacity", "commit_task_wave"])
@pytest.mark.parametrize("fault", ["old_owner", "lease_expired", "cancelled", "deadline"])
def test_pause_cannot_mutate_a_claim_it_no_longer_owns(db, method, fault):
    run = active(db)
    if fault != "old_owner":
        field = {"lease_expired": "lease_expires_at", "cancelled": "cancel_requested_at", "deadline": "deadline_at"}[fault]
        with db.engine.begin() as conn:
            conn.execute(text(f"UPDATE agent_runs SET {field}=:past WHERE id=:id"), {
                "past": utcnow() - timedelta(seconds=1), "id": run["id"],
            })
    before = db.run_trace("dist-1", run["id"])
    args = (run["id"],)
    if method == "commit_task_wave":
        args += ([{"idempotency_key": "never-created", "run_type": "tool", "input": {}, "started": {}}], {})
    assert not getattr(db, method)(*args, lease_owner="stale" if fault == "old_owner" else "worker")
    assert db.run_trace("dist-1", run["id"]) == before
    assert not db.find_runs_by_owner(run["id"])


def test_content_correction_has_its_own_counter_and_action_record(db):
    run = active(db)
    with bind_call_context(db=db, run_id=run["id"]):
        assert content_repair("JSON 缺字段", remaining=2).action == "repair"
    saved = db.find_agent_run_by_id(run["id"])
    assert saved["content_repairs"] == 1
    assert saved["execution_failures"] == saved["infrastructure_attempts"] == 0
    event = next(row for row in db.run_trace("dist-1", run["id"])["events"] if row["event_type"] == "recovery.decided")
    assert event["payload_json"]["policy_version"] == "recovery-v1"
    assert event["payload_json"]["remaining"] == 2


@pytest.mark.parametrize("status", ["failed", "succeeded"])
def test_expired_claim_cannot_write_a_terminal_status(db, status):
    run = active(db)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE agent_runs SET lease_expires_at=:past WHERE id=:id"), {
            "past": utcnow() - timedelta(seconds=1), "id": run["id"],
        })
    before = db.run_trace("dist-1", run["id"])
    assert db.finalize_run_row(run["id"], Outcome(kind=status), lease_owner="worker") is None
    assert db.run_trace("dist-1", run["id"]) == before


def test_valid_claim_cannot_write_success_past_absolute_deadline(db):
    run = active(db)
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE agent_runs SET deadline_at=:past WHERE id=:id"), {
            "past": utcnow() - timedelta(seconds=1), "id": run["id"],
        })
    row = db.finalize_run_row(run["id"], Outcome(kind="succeeded"), lease_owner="worker")
    assert row["status"] == "failed" and row["error_json"]["code"] == "COST_BUDGET_EXCEEDED"
    assert len(db.list_dead_letter_jobs(run["id"])) == 1


@pytest.mark.parametrize("error,expected_failures", [(ConnectionError("发布断连"), 3), (TypeError("发布代码错误"), 1)])
def test_publisher_preserves_native_error_and_uses_shared_decision(db, error, expected_failures):
    from backend.resilience import observe_error

    run, _ = db.create_agent_run("dist-1", "u-a", "tool", "publisher-diagnostic", {})
    box = db.find_pending_outbox_jobs()[0]
    observe_error(error, boundary="broker", provider="celery", operation="celery.publish")
    for _ in range(expected_failures):
        updated, _ = db.mark_outbox_retry(box["id"], error)
    assert updated["status"] == "failed"
    assert updated["last_error_json"]["exc_type"] == type(error).__name__
    assert db.find_agent_run_by_id(run["id"])["execution_failures"] == 0
    assert db.list_dead_letter_jobs(run["id"])[0]["error_json"]["boundary"] == "broker"
