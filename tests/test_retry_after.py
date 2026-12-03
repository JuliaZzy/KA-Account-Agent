"""厂商等待下限、长等待和任务期限的回归验证。"""

from datetime import timedelta

import pytest

from backend.db import utcnow
from backend.resilience import parse_retry_after
from backend.services.run_worker import _provider_delay


@pytest.mark.parametrize("seconds", [0, 12, 100, 300, 1000])
@pytest.mark.parametrize("jitter", [0, 1])
def test_retry_after_is_never_shortened(monkeypatch, seconds, jitter):
    monkeypatch.setattr("backend.services.run_worker.random.uniform", lambda low, high: (low, high)[jitter])
    delay = _provider_delay(seconds).total_seconds()
    assert seconds <= delay <= seconds + min(30, seconds * 0.1)


@pytest.mark.parametrize("header", ["NaN", "inf", "-1", "-inf"])
def test_invalid_retry_after_is_not_a_wait(header):
    assert parse_retry_after(header) is None


def test_wait_beyond_deadline_closes_without_early_outbox(db):
    run, _ = db.create_agent_run("dist-1", "u-a", "chat", "retry-after-deadline", {}, max_duration_seconds=60)
    run_id = run["id"]
    db.mark_outbox_dispatched(db.find_pending_outbox_jobs()[0]["id"])
    db.claim_chat_turn(run_id, "worker", utcnow() + timedelta(minutes=5))
    assert db.schedule_retry(run_id, {
        "kind": "rate_limited", "code": "PROVIDER_RATE_LIMITED", "retry_after_seconds": 100,
    }, (timedelta(seconds=1),), lease_owner="worker", spend_attempt=False,
        delay=_provider_delay(100)) == "dead_letter"
    row = db.find_agent_run_by_id(run_id)
    assert row["status"] == "failed"
    assert row["error_json"]["code"] == "COST_BUDGET_EXCEEDED"
    assert not db.find_pending_outbox_jobs()


def test_long_retry_after_is_kept_when_deadline_allows_it(db):
    run, _ = db.create_agent_run("dist-1", "u-a", "chat", "retry-after-long", {})
    db.mark_outbox_dispatched(db.find_pending_outbox_jobs()[0]["id"])
    db.claim_chat_turn(run["id"], "worker", utcnow() + timedelta(minutes=5))
    before = utcnow()
    assert db.schedule_retry(run["id"], {"kind": "rate_limited"}, (timedelta(seconds=1),),
        lease_owner="worker", spend_attempt=False, delay=_provider_delay(1000)) == "retry"
    boxes = db.run_trace("dist-1", run["id"])["outbox"]
    assert next(box for box in boxes if box["status"] == "pending")["next_attempt_at"] >= before + timedelta(seconds=1000)
