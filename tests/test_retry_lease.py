"""复现检查租约后被回收的窗口，保证迟到 worker 不修改新认领者的任何状态。"""

import threading
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from backend.celery.tasks import claim_owner
from backend.db import utcnow
from backend.llm.calls import ModelOutputError
from backend.repositories.run_repository import schedule_retry
from backend.resilience import ModelCapacityExceeded, ProviderError
from backend.services import run_worker

DELAYS = (timedelta(0),)
ERROR = {"kind": "invalid_json", "code": "INVALID_JSON", "message": "旧调用失败"}


def queued(db):
    run, _ = db.create_agent_run("dist-1", "u-a", "po", "retry-lease", {})
    for box in db.find_pending_outbox_jobs():
        db.mark_outbox_dispatched(box["id"])
    return run["id"]


@pytest.mark.parametrize("failure", [
    ModelOutputError("JSON 不合法"),
    ProviderError("qwen", "qwen3.7-flash", "network"),
    ModelCapacityExceeded("qwen", "qwen3.7-flash"),
    OperationalError("SELECT 1", {}, Exception("数据库连接中断")),
])
def test_old_worker_retry_after_sweep_and_new_claim_is_a_noop(db, monkeypatch, failure):
    run_id = queued(db)
    old_owner, new_owner = claim_owner(), claim_owner()
    ready, resume = threading.Event(), threading.Event()
    errors, returned = [], []
    original = run_worker.schedule_retry

    def delayed_retry(*args, **kwargs):
        # 此处是 worker 的前置续租已经成功、数据库重试事务尚未开始的窗口。
        ready.set()
        assert resume.wait(5)
        value = original(*args, **kwargs)
        returned.append(value)
        return value

    monkeypatch.setattr(run_worker, "schedule_retry", delayed_retry)

    def fail(_run):
        raise failure

    def old_worker():
        try:
            run_worker.work_once(db, old_owner, fail, DELAYS, run_id=run_id, take_run_gate=False)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=old_worker)
    thread.start()
    try:
        assert ready.wait(5)
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE agent_runs SET lease_expires_at = :past WHERE id = :id"),
                         {"past": utcnow() - timedelta(seconds=1), "id": run_id})
        assert db.sweep_expired_leases()[0] == 1
        assert db.claim_chat_turn(run_id, new_owner, utcnow() + timedelta(minutes=5)) is not None
        db.note_running_reply(run_id, "新 worker 的回答", generation_id="new-generation")
        db.append_checkpoint(run_id, {"context": [], "completed_tool_calls": [], "last": "user"})
        before = db.run_trace("dist-1", run_id)
        resume.set()
        thread.join(5)
        assert not thread.is_alive() and not errors
        assert returned == [None]
        # 包括 run、计数、回复、checkpoint、事件、outbox 和死信，全部保持原样。
        assert db.run_trace("dist-1", run_id) == before
        assert schedule_retry(db, run_id, ERROR, DELAYS, lease_owner=new_owner) == "retry"
        assert db.find_agent_run_by_id(run_id)["execution_failures"] == 1
    finally:
        resume.set()
        thread.join(5)


@pytest.mark.parametrize("owner", [None, "", "different-owner"])
@pytest.mark.parametrize("spend", [True, False])
def test_missing_or_wrong_owner_cannot_mutate_a_running_run(db, owner, spend):
    run_id = queued(db)
    assert db.claim_chat_turn(run_id, "current", utcnow() + timedelta(minutes=5))
    before = db.run_trace("dist-1", run_id)
    assert db.schedule_retry(run_id, ERROR, DELAYS, lease_owner=owner, spend_attempt=spend) is None
    assert db.run_trace("dist-1", run_id) == before


def test_lease_expiring_while_waiting_for_row_lock_is_rejected(db, monkeypatch):
    run_id = queued(db)
    clock = [utcnow()]
    assert db.claim_chat_turn(run_id, "current", clock[0] + timedelta(seconds=1))
    monkeypatch.setattr("backend.db.database.queue.utcnow", lambda: clock[0])
    before = db.run_trace("dist-1", run_id)
    entered = threading.Event()
    original = db._lock_running_run
    returned, errors = [], []

    def locking(*args):
        entered.set()
        return original(*args)

    monkeypatch.setattr(db, "_lock_running_run", locking)

    def retry():
        try:
            returned.append(db.schedule_retry(run_id, ERROR, DELAYS, lease_owner="current"))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=retry)
    try:
        with db.engine.begin() as conn:
            conn.execute(text("SELECT id FROM agent_runs WHERE id = :id FOR UPDATE"), {"id": run_id})
            thread.start()
            assert entered.wait(5)
            clock[0] += timedelta(seconds=2)
        thread.join(5)
        assert not thread.is_alive() and not errors
        assert returned == [None]
        assert db.run_trace("dist-1", run_id) == before
    finally:
        thread.join(5)


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_current_owner_settles_stop_flags_instead_of_requeueing(db, stop):
    run_id = queued(db)
    assert db.claim_chat_turn(run_id, "current", utcnow() + timedelta(minutes=5))
    with db.engine.begin() as conn:
        column = "cancel_requested_at" if stop == "cancel" else "deadline_at"
        conn.execute(text(f"UPDATE agent_runs SET {column} = :past WHERE id = :id"),
                     {"past": utcnow() - timedelta(seconds=1), "id": run_id})
    assert db.schedule_retry(run_id, ERROR, DELAYS, lease_owner="current") == "dead_letter"
    run = db.find_agent_run_by_id(run_id)
    assert run["status"] == ("cancelled" if stop == "cancel" else "failed")
    assert run["execution_failures"] == run["infrastructure_attempts"] == 0
    assert len(db.list_dead_letter_jobs(run_id)) == (0 if stop == "cancel" else 1)
    assert not [box for box in db.run_trace("dist-1", run_id)["outbox"] if box["status"] == "pending"]
