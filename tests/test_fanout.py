"""Several tasks in one turn share one reply. Redis holds the lock and the results."""

from __future__ import annotations

import threading

import pytest

from backend import service
from backend.db.outcome import Outcome
from backend.llm import FakeLLM
from backend.redis_store import begin_turn, drop_turn, fx_drop, fx_put, load_results, store_result
from backend.schemas import PurchaseOrder
from backend.services.chat_run import work_chat
from backend.services.run_names import RunStatus
from backend.tools.exchange_rate import quote


def test_results_arrive_in_any_order_and_read_back_together():
    begin_turn("sess-redis", "turn-1", ["a", "b"])
    try:
        assert store_result("sess-redis", "turn-1", "b", {"id": "b", "ok": True, "payload": {"n": 2}}) == 1
        assert store_result("sess-redis", "turn-1", "a", {"id": "a", "ok": True, "payload": {"n": 1}}) == 0
        loaded = load_results("sess-redis", "turn-1")
        assert loaded["a"]["payload"]["n"] == 1 and loaded["b"]["payload"]["n"] == 2
    finally:
        drop_turn("sess-redis", "turn-1")


def test_dispatch_prior_rejects_missing_or_malformed_results():
    from backend.orchestrator.gather import _collect_prior
    from backend.orchestrator.plan import PlanTask

    ready = [PlanTask(id="next", kind="tool", name="translate", depends_on=["source"])]
    with pytest.raises(ValueError, match="missing result for dependency 'source'"):
        _collect_prior(ready, {})
    with pytest.raises(ValueError, match="expected object"):
        _collect_prior(ready, {"source": "bad"})
    with pytest.raises(ValueError, match="missing one of"):
        _collect_prior(ready, {"source": {"id": "source"}})


def test_cached_exchange_rate_skips_the_network(monkeypatch):
    fx_drop("USD", "EUR")
    fx_put("USD", "EUR", rate=2, date="2026-01-01", source="test")

    def boom(*_a, **_k):
        raise AssertionError("network")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    try:
        quoted = quote("USD", "EUR", amount=3)
        assert quoted["rate"] == 2 and quoted["converted"] == 6
    finally:
        fx_drop("USD", "EUR")


def test_one_reply_covers_contract_and_data(db, monkeypatch):
    db.insert_po(PurchaseOrder(**dict(
        id="po-fan", po_number="PO-FAN", brand_id="brand-1", distributor_id="dist-1", partnership_id="ps-1",
        status="submitted", currency="USD", payment_terms="net_30", incoterms="FOB", shipping_method="sea",
        eta_date=None, ship_to_country="US", notes=None, discount_amount=None, discount_percentage=None,
        subtotal_amount=1000, total_amount=1000,
    )), [], [])
    db.upsert_user("u-a", "dist-1", "Ada")
    sid = db.create_session("sess-fan", "ps-1", "u-a")["id"]
    from tests.test_text2sql import _models

    _models(monkeypatch, [
        {"tables": ["purchase_orders"]},
        {"sql": "SELECT total_amount FROM purchase_orders"},
    ])
    llm = FakeLLM(json_replies=[
        {"tags": ["data", "contract"], "title": "一起"},
        {"tasks": [
            {"id": "c", "kind": "agent", "name": "contract", "input": {}, "depends_on": []},
            {"id": "d", "kind": "agent", "name": "data", "input": {"question": "order total"}, "depends_on": []},
        ]},
    ], text_reply="合同还没有文件。总额 1000。")
    events = list(service.handle_message(
        db, llm, sid, "查一下订单总额，顺便看看合同", attachments=["agreement.pdf"],
    ))
    assert work_chat(db, llm, events[0]["run_id"]) is True
    history = db.session(sid)["history"]
    assert [message["role"] for message in history] == ["user", "assistant"]
    assert history[-1]["content"] == "合同还没有文件。总额 1000。"
    parent = db.find_agent_run_by_id(events[0]["run_id"])
    assert parent["parent_run_id"] is None
    children = db.find_runs_by_owner(parent["id"])
    assert {child["run_type"] for child in children} == {"contract", "data"}
    assert {row["run_type"] for row in db.find_runs_by_parent(parent["id"])} == {"open"}
    assert all(child["owner_run_id"] == parent["id"] for child in children)
    assert all(child["parent_run_id"] is None for child in children)


def test_a_declined_delete_is_a_fact_and_runs_nothing(db):
    import json

    from backend.orchestrator.gather import load_state

    db.upsert_user("u-a", "dist-1", "Ada")
    sid = db.create_session("sess-del", "ps-1", "u-a")["id"]
    db.update_session(sid, title="delete", tags=[])
    llm = FakeLLM(
        json_replies=[{
            "tasks": [],
            "company_mentions": [],
            "refers_to_current": False,
            "declined": {"action": "删除采购单", "reason": "not_supported"},
        }],
        text_reply="我没有执行这个操作。请在采购单页面自己处理。",
    )
    events = list(service.handle_message(db, llm, sid, "把采购单删掉"))
    run_id = events[0]["run_id"]
    assert work_chat(db, llm, run_id) is True
    assert db.find_runs_by_owner(run_id) == []
    shown = json.dumps(llm.calls, ensure_ascii=False)
    assert "本助手没有该操作，未执行任何修改" in shown
    assert "没有材料就按用户的话短答" not in shown
    assert "材料里没有失败记录" in shown
    state = load_state(db.latest_checkpoint(run_id)) or {}
    assert state.get("declined") == {"action": "删除采购单", "reason": "not_supported"}


def test_empty_plan_answers_without_child_runs(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    sid = db.create_session("sess-hi", "ps-1", "u-a")["id"]
    db.update_session(sid, title="hello", tags=[])
    llm = FakeLLM(text_reply="你好，需要什么？")
    events = list(service.handle_message(db, llm, sid, "你好"))
    run_id = events[0]["run_id"]
    assert work_chat(db, llm, run_id) is True
    assert db.find_agent_run_by_id(run_id)["status"] == "succeeded"
    assert db.find_runs_by_owner(run_id) == []
    assert db.session(sid)["history"][-1]["content"] == "你好，需要什么？"


def test_same_wave_is_two_child_runs(db, monkeypatch):
    from backend.services.chat_run import execute_chat
    from backend.services.run_worker import work_once

    db.insert_po(PurchaseOrder(**dict(
        id="po-wave", po_number="PO-WAVE", brand_id="brand-1", distributor_id="dist-1", partnership_id="ps-1",
        status="submitted", currency="USD", payment_terms="net_30", incoterms="FOB", shipping_method="sea",
        eta_date=None, ship_to_country="US", notes=None, discount_amount=None, discount_percentage=None,
        subtotal_amount=1000, total_amount=1000,
    )), [], [])
    db.upsert_user("u-a", "dist-1", "Ada")
    sid = db.create_session("sess-wave", "ps-1", "u-a")["id"]
    db.update_session(sid, title="wave", tags=["data"])
    from tests.test_text2sql import _models

    _models(monkeypatch, [
        {"tables": ["purchase_orders"]},
        {"sql": "SELECT total_amount FROM purchase_orders"},
    ])
    llm = FakeLLM(json_replies=[{
        "tasks": [
            {"id": "c", "kind": "agent", "name": "contract", "input": {}, "depends_on": []},
            {"id": "d", "kind": "agent", "name": "data", "input": {"question": "order total"}, "depends_on": []},
        ],
    }], text_reply="查完了。")
    events = list(service.handle_message(db, llm, sid, "总额和合同", attachments=["agreement.pdf"]))
    parent_id = events[0]["run_id"]
    execute = execute_chat(db, llm)
    assert work_once(db, "w1", execute, run_id=parent_id) is True
    assert db.find_agent_run_by_id(parent_id)["status"] == "waiting_for_tasks"
    children = db.find_runs_by_owner(parent_id)
    assert len(children) == 2
    assert {child["status"] for child in children} == {"queued"}
    events = db.list_run_events("dist-1", parent_id) or []
    assert sum(event["event_type"] == "tool.started" for event in events) == 2
    saved = db.latest_checkpoint(parent_id) or {}
    blob = (saved.get("state_json") or {}).get("orchestrator") or {}
    assert set(blob.get("wave_ids") or []) == {"c", "d"}
    assert blob.get("wave_id")
    for child in children:
        assert work_once(db, "w2", execute, run_id=child["id"]) is True
    assert db.find_agent_run_by_id(parent_id)["status"] == "queued"
    assert work_once(db, "w1", execute, run_id=parent_id) is True
    assert db.find_agent_run_by_id(parent_id)["status"] == "succeeded"
    assert db.session(sid)["history"][-1]["content"] == "查完了。"


def test_session_lock_is_exclusive():
    from backend.redis_store import hold_session

    order: list[str] = []
    holding = threading.Event()
    errors: list[BaseException] = []

    def first() -> None:
        try:
            with hold_session("sess-lock-test"):
                order.append("a")
                holding.set()
                threading.Event().wait(0.1)
        except BaseException as err:
            errors.append(err)

    def second() -> None:
        try:
            assert holding.wait(2)
            with hold_session("sess-lock-test"):
                order.append("b")
        except BaseException as err:
            errors.append(err)

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert errors == []
    assert order == ["a", "b"]


def test_sweep_wakes_a_parent_after_children_finish(db):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.services.run_worker import sweep_waiting_for_tasks

    db.upsert_user("u-a", "dist-1", "Ada")
    parent, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "owner-wait", {"session_id": "sess-sweep", "message": "hi"},
    )
    assert db.claim_chat_turn(parent["id"], "w1", utcnow() + timedelta(minutes=5)) is not None
    assert db.mark_waiting_for_tasks(parent["id"], {"wave_id": "w1"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is not None
    child, _created = db.create_agent_run(
        "dist-1", "u-a", "data", "child-done", {"session_id": "sess-sweep"},
        owner_run_id=parent["id"],
    )
    assert db.claim_chat_turn(child["id"], "w2", utcnow() + timedelta(minutes=5)) is not None
    assert db.finalize_run_row(child["id"], Outcome(kind="succeeded", output={"ok": True}), allowed_from=frozenset({RunStatus.RUNNING})) is not None
    assert sweep_waiting_for_tasks(db, stale_after=timedelta(0)) == 1
    assert db.find_agent_run_by_id(parent["id"])["status"] == "queued"


def test_sweep_leaves_a_parent_while_a_child_is_still_running(db):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.services.run_worker import sweep_waiting_for_tasks

    db.upsert_user("u-a", "dist-1", "Ada")
    parent, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "owner-busy", {"session_id": "sess-busy", "message": "hi"},
    )
    assert db.claim_chat_turn(parent["id"], "w1", utcnow() + timedelta(minutes=5)) is not None
    assert db.mark_waiting_for_tasks(parent["id"], {"wave_id": "w1"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is not None
    child, _created = db.create_agent_run(
        "dist-1", "u-a", "data", "child-run", {"session_id": "sess-busy"},
        owner_run_id=parent["id"],
    )
    assert db.claim_chat_turn(child["id"], "w2", utcnow() + timedelta(minutes=5)) is not None
    assert sweep_waiting_for_tasks(db, stale_after=timedelta(0)) == 0
    assert db.find_agent_run_by_id(parent["id"])["status"] == "waiting_for_tasks"


def _running_owner(db, key: str) -> dict:
    from datetime import timedelta

    from backend.db import utcnow

    db.upsert_user("u-a", "dist-1", "Ada")
    parent, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", key, {"session_id": "sess-commit", "message": "hi"},
    )
    assert db.claim_chat_turn(parent["id"], "w1", utcnow() + timedelta(minutes=5)) is not None
    return parent


def _wave_child(key: str, task_id: str) -> dict:
    return {
        "run_type": "data",
        "idempotency_key": key,
        "input": {"task_id": task_id, "wave_id": "wave-1"},
        "started": {"tool_name": "data.query", "task_id": task_id, "display": "data.query"},
    }


def _wave_checkpoint() -> dict:
    return {
        "context": [],
        "completed_tool_calls": [],
        "last": "user",
        "orchestrator": {
            "wave_id": "wave-1", "wave_ids": ["a", "b"], "tasks": [], "finished": [], "results": {},
        },
    }


def test_task_wave_commits_children_checkpoint_and_park_together(db):
    parent = _running_owner(db, "owner-commit")
    parked = db.commit_task_wave(parent["id"], [
        _wave_child("child-a", "a"),
        _wave_child("child-b", "b"),
    ], _wave_checkpoint(), {"wave_id": "wave-1", "task_ids": ["a", "b"]}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"])
    assert parked is not None and parked["status"] == "waiting_for_tasks"
    children = db.find_runs_by_owner(parent["id"])
    assert {child["idempotency_key"] for child in children} == {"child-a", "child-b"}
    assert {child["status"] for child in children} == {"queued"}
    # The owner's own execute row plus one per new child. A second park adds neither.
    assert len(db.find_pending_outbox_jobs()) == 3
    events = db.list_run_events("dist-1", parent["id"]) or []
    assert sum(event["event_type"] == "tool.started" for event in events) == 2
    assert db.latest_checkpoint(parent["id"]) is not None
    assert db.commit_task_wave(parent["id"], [
        _wave_child("child-a", "a"),
        _wave_child("child-b", "b"),
    ], _wave_checkpoint(), {"wave_id": "wave-1"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is None
    assert len(db.find_runs_by_owner(parent["id"])) == 2
    assert len(db.find_pending_outbox_jobs()) == 3


def test_task_wave_reuses_an_existing_child_without_a_second_outbox(db):
    parent = _running_owner(db, "owner-reuse")
    existing, created = db.create_agent_run(
        "dist-1", "u-a", "data", "child-a", {"task_id": "a"}, owner_run_id=parent["id"],
    )
    assert created is True
    parked = db.commit_task_wave(parent["id"], [
        _wave_child("child-a", "a"),
        _wave_child("child-b", "b"),
    ], _wave_checkpoint(), {"wave_id": "wave-1"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"])
    assert parked is not None
    children = db.find_runs_by_owner(parent["id"])
    assert len(children) == 2
    assert any(child["id"] == existing["id"] for child in children)
    assert len(db.find_pending_outbox_jobs()) == 3


def test_task_wave_rolls_back_when_a_child_insert_fails(db):
    from sqlalchemy.exc import SQLAlchemyError

    parent = _running_owner(db, "owner-rollback")
    try:
        db.commit_task_wave(parent["id"], [
            _wave_child("child-ok", "a"),
            _wave_child("x" * 201, "b"),
        ], _wave_checkpoint(), {"wave_id": "wave-1"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"])
    except SQLAlchemyError:
        pass
    else:
        raise AssertionError("oversized idempotency key should fail the wave")
    assert db.find_agent_run_by_id(parent["id"])["status"] == "running"
    assert db.find_agent_run_by_idempotency("dist-1", "child-ok") is None
    assert db.find_runs_by_owner(parent["id"]) == []
    assert db.latest_checkpoint(parent["id"]) is None
    assert len(db.find_pending_outbox_jobs()) == 1


def test_task_wave_leaves_a_running_owner_when_the_checkpoint_is_invalid(db):
    parent = _running_owner(db, "owner-bad-checkpoint")
    try:
        db.commit_task_wave(parent["id"], [_wave_child("child-ok", "a")], {"nope": True}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"])
    except ValueError:
        pass
    else:
        raise AssertionError("checkpoint should be rejected")
    assert db.find_agent_run_by_id(parent["id"])["status"] == "running"
    assert db.find_runs_by_owner(parent["id"]) == []


def test_a_failed_chat_turn_stays_in_the_session(db):
    from backend.resilience import ProviderError
    from backend.services.run_worker import PermanentRunError, work_once

    db.upsert_user("u-a", "dist-1", "Ada")
    sid = db.create_session("sess-fail-turn", "ps-1", "u-a")["id"]
    run, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "chat-fail-turn",
        {"session_id": sid, "message": "帮我生成一下红牛的今年5月的月报"},
    )

    def execute(_run):
        raise PermanentRunError("internal from deepseek deepseek-flash", code="PROVIDER_INTERNAL")

    assert work_once(db, "worker-a", execute, run_id=run["id"]) is True
    saved = db.session(sid)
    history = saved["history"]
    assert [item["role"] for item in history] == ["user", "assistant"]
    assert history[0]["content"] == "帮我生成一下红牛的今年5月的月报"
    assert history[1]["run_id"] == run["id"]
    assert history[1]["failed"] is True
    assert history[1]["content"].startswith("这次没有完成。")
    assert saved["title"] == "帮我生成一下红牛的今年5月的月报"
    assert work_once(db, "worker-a", execute, run_id=run["id"]) is True
    assert len(db.session(sid)["history"]) == 2

    retry_sid = db.create_session("sess-retry-turn", "ps-1", "u-a")["id"]
    retry, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "chat-retry-turn",
        {"session_id": retry_sid, "message": "再试一次"},
    )

    def retry_execute(_run):
        raise ProviderError("deepseek", "deepseek-flash", "rate_limited")

    assert work_once(db, "worker-a", retry_execute, run_id=retry["id"]) is True
    assert db.find_agent_run_by_id(retry["id"])["status"] == "queued"
    assert db.session(retry_sid)["history"] == []


def test_worker_hands_a_provider_failure_to_the_owner(db):
    from backend.orchestrator.gather import load_state
    from backend.resilience import ProviderError
    from backend.services.run_worker import work_once

    db.upsert_user("u-a", "dist-1", "Ada")
    parent, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "owner-provider", {"session_id": "sess-provider", "message": "月报"},
    )
    child, _created = db.create_agent_run(
        "dist-1", "u-a", "report", "child-provider", {
            "session_id": "sess-provider", "task_id": "1", "tool_name": "report.draft",
            "wave_id": "wave-provider", "owner_run_id": parent["id"],
        },
        owner_run_id=parent["id"],
    )

    def execute(_run):
        raise ProviderError("deepseek", "deepseek-flash", "authentication")

    assert work_once(db, "worker-a", execute, run_id=child["id"]) is True
    assert db.find_agent_run_by_id(child["id"])["status"] == "failed"
    state = load_state(db.latest_checkpoint(parent["id"]))
    assert state is not None
    assert state["results"]["1"]["ok"] is False
    assert "PROVIDER_AUTHENTICATION" in state["results"]["1"]["error"]
    events = db.list_run_events("dist-1", parent["id"]) or []
    assert any(event["event_type"] == "tool.failed" for event in events)


def test_sweep_records_a_failed_child_before_waking_the_owner(db):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.orchestrator.gather import load_state
    from backend.services.run_worker import sweep_waiting_for_tasks

    db.upsert_user("u-a", "dist-1", "Ada")
    parent, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "owner-missed", {"session_id": "sess-missed", "message": "月报"},
    )
    assert db.claim_chat_turn(parent["id"], "w1", utcnow() + timedelta(minutes=5)) is not None
    assert db.mark_waiting_for_tasks(parent["id"], {"wave_id": "wave-old"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is not None
    db.append_checkpoint(parent["id"], {
        "context": [], "completed_tool_calls": [], "last": "user",
        "orchestrator": {
            "tasks": [{"id": "1", "kind": "tool", "name": "report.draft", "input": {}, "depends_on": []}],
            "finished": [], "results": {}, "wave_id": "wave-old", "wave_ids": ["1"],
        },
    })
    child, _created = db.create_agent_run(
        "dist-1", "u-a", "report", "child-missed", {
            "session_id": "sess-missed", "task_id": "1", "tool_name": "report.draft", "wave_id": "wave-old",
        },
        owner_run_id=parent["id"],
    )
    assert db.claim_chat_turn(child["id"], "w2", utcnow() + timedelta(minutes=5)) is not None
    assert db.finalize_run_row(child["id"], Outcome(kind="failed", error={"code": "PROVIDER_INTERNAL", "message": "internal from deepseek"}, reason="permanent", dead_letter=True), allowed_from=frozenset({RunStatus.RUNNING})) is not None
    assert sweep_waiting_for_tasks(db, stale_after=timedelta(0)) == 1
    assert db.find_agent_run_by_id(parent["id"])["status"] == "queued"
    state = load_state(db.latest_checkpoint(parent["id"]))
    assert state["results"]["1"]["ok"] is False
    assert "PROVIDER_INTERNAL" in state["results"]["1"]["error"]


def test_sweep_forces_an_answer_after_three_empty_wakes(db):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.orchestrator.gather import load_state
    from backend.services.run_worker import sweep_waiting_for_tasks

    db.upsert_user("u-a", "dist-1", "Ada")
    parent, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "owner-spin", {"session_id": "sess-spin", "message": "月报"},
    )
    checkpoint = {
        "context": [], "completed_tool_calls": [], "last": "user",
        "orchestrator": {
            "tasks": [{"id": "1", "kind": "tool", "name": "report.draft", "input": {}, "depends_on": []}],
            "finished": [], "results": {}, "wave_id": "wave-spin", "wave_ids": ["1"],
        },
    }
    woke = []
    for _ in range(3):
        assert db.claim_chat_turn(parent["id"], "w", utcnow() + timedelta(minutes=5)) is not None
        assert db.mark_waiting_for_tasks(parent["id"], {"wave_id": "wave-spin"}, lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is not None
        if db.latest_checkpoint(parent["id"]) is None:
            db.append_checkpoint(parent["id"], checkpoint)
        woke.append(sweep_waiting_for_tasks(db, stale_after=timedelta(0)))
    assert woke[:2] == [1, 1]
    state = load_state(db.latest_checkpoint(parent["id"]))
    assert state["results"]["1"]["ok"] is False
    assert state["results"]["1"]["error"].startswith("WAVE_STALE:")
    assert "1" in state["finished"]
    assert db.find_agent_run_by_id(parent["id"])["status"] == "queued"


def test_dispatch_uses_a_failed_child_instead_of_waiting(db):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.orchestrator.gather import dispatch_wave, load_state
    from backend.orchestrator.plan import PlanTask

    parent = _running_owner(db, "owner-terminal-child")
    key = f"chat:sess-commit:{parent['id']}:1"
    child, _created = db.create_agent_run(
        "dist-1", "u-a", "report", key, {
            "session_id": "sess-commit", "task_id": "1", "tool_name": "report.draft", "wave_id": "old",
        },
        owner_run_id=parent["id"],
    )
    assert db.claim_chat_turn(child["id"], "w2", utcnow() + timedelta(minutes=5)) is not None
    assert db.finalize_run_row(child["id"], Outcome(kind="failed", error={"code": "PROVIDER_INTERNAL", "message": "internal"}, reason="permanent", dead_letter=True), allowed_from=frozenset({RunStatus.RUNNING})) is not None
    parked = dispatch_wave(
        db, parent, {"id": "sess-commit"},
        [PlanTask(id="1", kind="tool", name="report.draft")],
        [], {}, {"message": "月报"},
    )
    assert parked is None
    assert db.find_agent_run_by_id(parent["id"])["status"] == "running"
    state = load_state(db.latest_checkpoint(parent["id"]))
    assert state["results"]["1"]["ok"] is False
    assert [row["id"] for row in db.find_runs_by_owner(parent["id"])] == [child["id"]]


def test_task_wave_does_not_park_after_cancel_was_requested(db):
    parent = _running_owner(db, "owner-cancel")
    assert db.request_run_cancel("dist-1", parent["id"], "stop") is not None
    assert db.commit_task_wave(
        parent["id"], [_wave_child("child-a", "a")], _wave_checkpoint(), {"wave_id": "wave-1"},
     lease_owner=db.find_agent_run_by_id(parent["id"])["lease_owner"]) is None
    assert db.find_agent_run_by_id(parent["id"])["status"] == "running"
    assert db.find_runs_by_owner(parent["id"]) == []
