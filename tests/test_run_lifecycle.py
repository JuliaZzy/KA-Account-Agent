"""统一预算、祖先截止时间和跨 worker 取消传播的故障注入。"""

import asyncio
import threading
from datetime import timedelta

import pytest
from sqlalchemy import text

from backend.db import utcnow
from backend.db.outcome import Outcome
from backend.orchestrator.gather import checkpoint_state
from backend.run_policy import run_budget_for
from backend.services.run_worker import work_once


def create(db, key, kind="report", **kwargs):
    return db.create_agent_run("dist-1", "u-a", kind, key, {}, **kwargs)[0]


def claim(db, run):
    for box in db.run_trace("dist-1", run["id"])["outbox"]:
        if box["status"] == "pending":
            db.mark_outbox_dispatched(box["id"])
    claimed = db.claim_chat_turn(run["id"], "worker", utcnow() + timedelta(minutes=5))
    assert claimed is not None
    return claimed


def test_wave_and_direct_children_use_the_same_policy_and_ancestor_deadline(db):
    parent = create(db, "parent", "chat", max_duration_seconds=30)
    claim(db, parent)
    direct = create(db, "direct", owner_run_id=parent["id"])
    assert db.commit_task_wave(parent["id"], [{
        "run_type": "report", "idempotency_key": "wave", "input": {}, "started": {},
    }], checkpoint_state([], [], {}), lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is not None
    wave = next(row for row in db.find_runs_by_owner(parent["id"]) if row["id"] != direct["id"])
    for child in (direct, wave):
        assert child["max_model_calls"] == run_budget_for("report").max_model_calls
        assert child["max_tokens"] == run_budget_for("report").max_tokens
        assert child["deadline_at"] == parent["deadline_at"]
    unknown = create(db, "unknown", "new-agent")
    assert unknown["max_duration_seconds"] > 0 and unknown["max_model_calls"] > 0


def test_infrastructure_wait_cannot_extend_absolute_deadline(db, monkeypatch):
    run = create(db, "deadline", max_duration_seconds=20)
    claim(db, run)
    assert db.schedule_retry(run["id"], {"kind": "network"}, (timedelta(seconds=1),),
                             lease_owner="worker", spend_attempt=False, delay=timedelta(hours=1)) == "dead_letter"
    current = db.find_agent_run_by_id(run["id"])
    assert current["deadline_at"] == run["deadline_at"]
    assert not any(row["status"] == "pending" for row in db.run_trace("dist-1", run["id"])["outbox"])
    assert db.find_agent_run_by_id(run["id"])["status"] == "failed"
    assert len(db.list_dead_letter_jobs(run["id"])) == 1


@pytest.mark.parametrize("reason", ["cancel", "failed", "succeeded"])
def test_parent_stop_cancels_running_child_and_waiting_grandchild(db, monkeypatch, reason):
    monkeypatch.setattr("backend.services.run_execution.CONTROL_POLL_SECONDS", 0.01)
    parent = create(db, "parent", "chat")
    claim(db, parent)
    child = create(db, "child", owner_run_id=parent["id"])
    grandchild = create(db, "grandchild", owner_run_id=child["id"])
    started, cleaned = threading.Event(), threading.Event()
    errors = []

    async def execute(_run):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    def worker():
        try:
            work_once(db, "worker-child", execute, run_id=child["id"], take_run_gate=False)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert started.wait(3)
        if reason == "cancel":
            db.request_run_cancel("dist-1", parent["id"], "用户停止")
        else:
            assert db.finalize_run_row(parent["id"], Outcome(kind=reason), lease_owner="worker")
        thread.join(3)
        assert not thread.is_alive() and not errors
        assert cleaned.is_set()
        assert db.find_agent_run_by_id(child["id"])["status"] == "cancelled"
        assert db.find_agent_run_by_id(grandchild["id"])["status"] == "cancelled"
        for run in (child, grandchild):
            assert not [row for row in db.run_trace("dist-1", run["id"])["outbox"] if row["status"] == "pending"]
    finally:
        db.request_run_cancel("dist-1", child["id"], "测试清理")
        thread.join(3)


def test_worker_stops_a_running_coroutine_when_deadline_passes(db, monkeypatch):
    monkeypatch.setattr("backend.services.run_execution.CONTROL_POLL_SECONDS", 0.01)
    run = create(db, "active-deadline")
    stopped = threading.Event()

    async def execute(_run):
        try:
            with db.engine.begin() as conn:
                conn.execute(text("UPDATE agent_runs SET deadline_at = :deadline WHERE id = :id"),
                             {"deadline": utcnow() - timedelta(seconds=1), "id": run["id"]})
            await asyncio.Event().wait()
        finally:
            stopped.set()

    assert work_once(db, "worker", execute, run_id=run["id"], take_run_gate=False)
    assert stopped.is_set()
    assert db.find_agent_run_by_id(run["id"])["status"] == "failed"
    assert db.list_dead_letter_jobs(run["id"])[0]["error_json"]["code"] == "COST_BUDGET_EXCEEDED"


def test_model_boundary_rejects_expired_run_before_provider_call(db):
    from backend.llm import FakeLLM
    from backend.llm.calls import qwen_text_async
    from backend.run_policy import RunStopped
    from backend.services.run_names import StepType

    run = create(db, "model-deadline", max_duration_seconds=0)
    claim(db, run)
    step = db.insert_step(run["id"], StepType.MODEL, "model.call", {})
    llm = FakeLLM(text_reply="不应调用")
    with pytest.raises(RunStopped):
        asyncio.run(qwen_text_async(client=llm, system="测试", messages=[], db=db,
                                   run_id=run["id"], step_id=step["id"], purpose="orchestrator.answer"))
    assert llm.calls == []


def test_migration_backfills_child_budget_and_inherits_parent_deadline(db):
    from alembic import command

    from backend.db.engine import alembic_config

    parent = create(db, "old-parent", "chat", max_duration_seconds=30)
    child = create(db, "old-child", owner_run_id=parent["id"])
    cfg = alembic_config()
    with db.engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "14135f7a1160")
        conn.execute(text("""
            UPDATE agent_runs SET max_model_calls = NULL, max_tokens = NULL, max_duration_seconds = NULL
            WHERE id = :id
        """), {"id": child["id"]})
        command.upgrade(cfg, "head")
    current = db.find_agent_run_by_id(child["id"])
    assert current["max_model_calls"] == run_budget_for("report").max_model_calls
    assert current["max_tokens"] == run_budget_for("report").max_tokens
    assert current["deadline_at"] == parent["deadline_at"]


def test_cancel_between_claim_and_coroutine_start_sends_no_work(db):
    run = create(db, "cancel-before-start")
    called = []

    async def body():
        called.append(True)
        return {"ok": True}

    def prepare(_run):
        db.request_run_cancel("dist-1", run["id"], "停止")
        return body()

    assert work_once(db, "worker", prepare, run_id=run["id"], take_run_gate=False)
    assert called == []
    assert db.find_agent_run_by_id(run["id"])["status"] == "cancelled"
