"""模型被取消或耗尽任务期限时，调用账本、步骤与事件必须一起收尾。"""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import text

from backend.db import utcnow
from backend.llm import FakeLLM, calls
from backend.services.run_worker import work_once


def _blocked_model(monkeypatch, on_started=None):
    entered = asyncio.Event()
    cleaned = []
    released = []

    class Held:
        lost = False

        def release(self):
            released.append(True)

    async def invoke(**kwargs):
        llm = kwargs["client"]
        assert isinstance(llm, FakeLLM)
        llm.calls.append({"model": kwargs["model_name"]})
        entered.set()
        if on_started is not None:
            on_started()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.append(True)

    def unexpected_health_write(*_args, **_kwargs):
        pytest.fail("取消不应改变供应商健康统计")

    monkeypatch.setattr(calls, "_invoke", invoke)
    monkeypatch.setattr(calls, "acquire_model", lambda _brand: Held())
    monkeypatch.setattr(calls, "_record_breaker", unexpected_health_write)
    monkeypatch.setattr(calls.breaker, "record_success", unexpected_health_write)
    return entered, cleaned, released


def _model_call(db, run, step, llm):
    return calls.call_model_async(
        calls.QWEN_PLAN, brand="qwen", kind="chat_completion", expect="json",
        system="给会话命名", messages=[{"role": "user", "content": "你好"}],
        purpose="session.title", client=llm, db=db, run_id=run["id"], step_id=step["id"],
    )


def _assert_closed(db, run, code):
    trace = db.run_trace("dist-1", run["id"])
    assert len(trace["model_calls"]) == len(trace["steps"]) == 1
    model = trace["model_calls"][0]
    step = trace["steps"][0]
    assert model["status"] == step["status"] == "failed"
    assert model["error_json"]["code"] == step["error_json"]["code"] == code
    assert model["error_json"]["boundary"] == "run_control"
    assert model["usage_source"] == "unknown"
    assert model["prompt_tokens"] == model["completion_tokens"] == 0
    assert model["cache_hit_tokens"] is None
    assert step["ended_at"] is not None
    events = trace["events"]
    started = [e["payload_json"] for e in events if e["event_type"] == "model.started"]
    failed = [e["payload_json"] for e in events if e["event_type"] == "model.failed"]
    assert len(started) == len(failed) == 1
    assert failed[0]["call_id"] == started[0]["call_id"]
    assert failed[0]["trace_id"] == run["trace_id"]
    assert failed[0]["model_call_id"] == model["id"]
    assert failed[0]["step_id"] == step["id"]
    assert failed[0]["cancelled"] is True
    assert failed[0]["error"] == code
    assert failed[0]["usage_source"] == "unknown"
    assert sum(e["event_type"] == "step.failed" for e in events) == 1
    assert not [e for e in events if e["event_type"] in {
        "model.completed", "model.route_fallback", "run.retry_scheduled", "recovery.decided",
    }]
    usage = db.list_usage_records(run["id"])
    assert len(usage) == 1
    assert usage[0]["usage_source"] == "unknown"
    assert usage[0]["total_tokens"] == 0
    assert db.org_daily_usage("dist-1")["unknown_usage_calls"] == 1
    return trace


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_worker_model_stop_closes_ledger_without_retry_or_fallback(db, monkeypatch, stop):
    monkeypatch.setattr("backend.services.run_execution.CONTROL_POLL_SECONDS", 0.01)
    run, _ = db.create_agent_run("dist-1", "u-a", "open", f"model-{stop}", {})

    def stop_run():
        if stop == "cancel":
            db.request_run_cancel("dist-1", run["id"], "用户停止")
        else:
            with db.engine.begin() as connection:
                connection.execute(text("UPDATE agent_runs SET deadline_at=:deadline WHERE id=:id"),
                                   {"id": run["id"], "deadline": utcnow() - timedelta(seconds=1)})

    _, cleaned, released = _blocked_model(monkeypatch, stop_run)
    # 替身留着上一次 usage，取消的新调用不能把它当成本次用量。
    llm = FakeLLM(last_usage={"prompt_tokens": 999, "completion_tokens": 999})

    async def execute(current):
        step = db.insert_step(current["id"], "model", "model", {})
        return await _model_call(db, current, step, llm)

    assert work_once(db, "test-worker", execute, run_id=run["id"], take_run_gate=False)
    code = "RUN_CANCELLED" if stop == "cancel" else "COST_BUDGET_EXCEEDED"
    trace = _assert_closed(db, run, code)
    assert trace["run"]["status"] == ("cancelled" if stop == "cancel" else "failed")
    assert len(trace["dead_letters"]) == (0 if stop == "cancel" else 1)
    assert not [row for row in trace["outbox"] if row["status"] == "pending"]
    assert len(llm.calls) == len(cleaned) == len(released) == 1


def _claimed(db, key):
    run, _ = db.create_agent_run("dist-1", "u-a", "open", key, {})
    assert db.claim_chat_turn(run["id"], "test-worker", utcnow() + timedelta(minutes=5))
    step = db.insert_step(run["id"], "model", "model", {})
    return run, step


def test_sibling_failure_closes_cancelled_model_without_changing_run_state(db, monkeypatch):
    run, step = _claimed(db, "sibling-cancel")
    entered, cleaned, released = _blocked_model(monkeypatch)
    llm = FakeLLM()

    async def fail_sibling():
        await entered.wait()
        raise ValueError("必选兄弟任务失败")

    async def execute():
        async with asyncio.TaskGroup() as group:
            group.create_task(_model_call(db, run, step, llm))
            group.create_task(fail_sibling())

    with pytest.raises(ExceptionGroup) as caught:
        asyncio.run(execute())
    assert len(caught.value.exceptions) == 1
    assert isinstance(caught.value.exceptions[0], ValueError)
    trace = _assert_closed(db, run, "RUN_CANCELLED")
    assert trace["run"]["status"] == "running"
    assert len(llm.calls) == len(cleaned) == len(released) == 1


def test_cancelled_model_audit_rolls_back_together_and_preserves_cancellation(db, monkeypatch, caplog):
    run, step = _claimed(db, "audit-write-failure")
    entered, cleaned, released = _blocked_model(monkeypatch)
    append_event = db._append_event

    def fail_end_event(session, run_id, event_type, payload, now):
        if event_type == "model.failed":
            raise RuntimeError("注入结束事件落库失败")
        return append_event(session, run_id, event_type, payload, now)

    monkeypatch.setattr(db, "_append_event", fail_end_event)

    async def execute():
        task = asyncio.create_task(_model_call(db, run, step, FakeLLM()))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(execute())
    trace = db.run_trace("dist-1", run["id"])
    assert trace["model_calls"] == db.list_usage_records(run["id"]) == []
    assert trace["steps"][0]["status"] == "running"
    assert not [e for e in trace["events"] if e["event_type"] in {"step.failed", "model.failed"}]
    assert "记录模型取消失败" in caplog.text
    assert len(cleaned) == len(released) == 1
