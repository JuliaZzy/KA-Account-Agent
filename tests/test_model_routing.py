"""Tests for the versioned model-route policy and fallback selection."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from backend.db import utcnow
from backend.llm import calls
from backend.llm.calls import ModelResult, qwen_json_async
from backend.llm.routing import (
    ROUTES,
    ROUTING_POLICY_VERSION,
    RouteCandidate,
    RoutePolicy,
    policy_for,
    quality_check,
    run_budget_for,
)
from backend.resilience import ClassifiedError, ProviderError, classify

_ALLOWED_FALLBACK = {"provider", "capacity", "invalid_json", "quality_gate_failed"}


def test_route_fallback_groups_stay_on_the_allowlist():
    seen = [set(policy.fallback_on) for policy in ROUTES.values()]
    unnamed = policy_for("not.registered", requested_provider="qwen", requested_model="qwen3.7-flash")
    assert unnamed is not None
    seen.append(set(unnamed.fallback_on))
    for groups in seen:
        assert groups <= _ALLOWED_FALLBACK


def qwen_json(**kwargs):
    return asyncio.run(qwen_json_async(**kwargs))


class _TraceDb:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def model_budget(self, _run_id: str) -> dict[str, str]:
        return {"org_id": "org-1", "trace_id": "trace-1"}

    def append_run_event(self, _org_id: str, _run_id: str, event_type: str, payload: dict) -> None:
        self.events.append((event_type, payload))

    def run_trace(self, _org_id: str, _run_id: str) -> dict:
        return {
            "events": [
                {"event_type": event_type, "payload_json": payload}
                for event_type, payload in self.events
            ]
        }


class _ScriptedChat:
    """Duck-typed vendor stand-in. No complete_json, so the real ledger still runs."""

    def __init__(self, bodies: list[dict]) -> None:
        self.bodies = list(bodies)
        self.last_usage = {"prompt_tokens": 4, "completion_tokens": 2}

    def chat_completion(self, **_kwargs):
        body = self.bodies.pop(0)
        return {"choices": [{"message": {"content": json.dumps(body)}}]}


def test_plan_policy_has_primary_fallback_and_budget_metadata():
    policy = policy_for("orchestrator.plan")

    assert policy is not None
    assert ROUTING_POLICY_VERSION == "model-routing-v1"
    assert policy.primary.model == "qwen3.7-flash"
    assert policy.fallbacks[0].model == "deepseek-flash"
    assert policy.max_tokens == 1200
    assert policy.max_model_calls == 4


def test_chat_and_open_runs_have_safety_net_budgets():
    chat = run_budget_for("chat")
    opened = run_budget_for("open")

    assert chat.max_model_calls == 8
    assert chat.max_tokens == 32_000
    assert chat.max_duration_seconds == 2 * 60 * 60
    assert opened.max_model_calls == 4
    assert opened.max_tokens == 8_000
    assert run_budget_for("po").max_model_calls == 16


def test_unknown_quality_gate_fails_closed():
    policy = RoutePolicy(
        task="test",
        primary=RouteCandidate("fake", "fake-model"),
        quality_gate="valid_task_plans",
    )

    passed, reason = quality_check(policy, {"tasks": []})

    assert passed is False
    assert reason == "unknown_quality_gate:valid_task_plans"


def test_task_plan_quality_check_handles_a_deep_dependency_chain_iteratively():
    tasks = [
        {
            "id": f"task-{index}",
            "kind": "tool",
            "name": "echo",
            "depends_on": [] if index == 0 else [f"task-{index - 1}"],
        }
        for index in range(1200)
    ]

    passed, reason = quality_check(
        RoutePolicy("test", RouteCandidate("fake", "fake"), quality_gate="valid_task_plan"),
        {"tasks": tasks},
    )

    assert passed is True
    assert reason == "valid_task_plan"


def test_unknown_purpose_keeps_the_requested_model(monkeypatch):
    seen: list[tuple[str, str]] = []

    def fake_once(model_name: str, **kwargs):
        seen.append((model_name, kwargs["brand"]))
        return ModelResult("fake", model_name, {"ok": True}, 1, 1, "estimated")

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    result = asyncio.run(calls.call_model_async(
        "existing-model", brand="deepseek", kind="response", expect="json", purpose="other.task",
    ))

    assert result.body == {"ok": True}
    assert seen == [("existing-model", "deepseek")]


def test_blank_purpose_does_not_select_a_route(monkeypatch):
    seen: list[str] = []

    def fake_once(model_name: str, **kwargs):
        seen.append(kwargs["brand"])
        return ModelResult("fake", model_name, {"ok": True}, 1, 1, "estimated")

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    result = asyncio.run(calls.call_model_async(
        "existing-model", brand="deepseek", kind="response", expect="json",
    ))

    assert result.body == {"ok": True}
    assert seen == ["deepseek"]


def test_named_purposes_receive_a_compatible_route():
    for purpose, primary in (
        ("session.title", "qwen3.7-flash"),
        ("memory.fold", "qwen3.7-flash"),
        ("po.claim", "qwen3.7-flash"),
        ("po.resolve", "qwen3.7-flash"),
        ("brand.query", "qwen3.7-flash"),
        ("brand.answer", "qwen3.7-flash"),
        ("translate", "qwen3.7-flash"),
        ("contract.select", "qwen3.7-flash"),
        ("report", "deepseek-flash"),
        ("report.write", "deepseek-flash"),
        ("report.review", "qwen3.7-flash"),
        ("report.revise", "deepseek-flash"),
        ("report.optional", "deepseek-flash"),
        ("contract.extract", "deepseek-flash"),
        ("code.fix", "deepseek-flash"),
    ):
        policy = policy_for(purpose)
        assert policy is not None
        assert policy.primary.model == primary
        assert policy.fallbacks[0].model in {"deepseek-flash", "qwen3.7-flash"}


def test_answer_policy_prefers_cheap_qwen():
    policy = policy_for("orchestrator.answer")
    assert policy is not None
    assert policy.primary.model == "qwen3.7-flash"
    assert policy.fallbacks[0].model == "deepseek-flash"


def test_internal_provider_error_does_not_fall_back(monkeypatch):
    seen: list[str] = []

    def fake_once(model_name: str, **kwargs):
        seen.append(model_name)
        raise ProviderError("qwen", model_name, "internal")

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    with pytest.raises(ProviderError) as caught:
        asyncio.run(calls.call_model_async(
            "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
            purpose="orchestrator.plan",
        ))

    assert caught.value.kind == "internal"
    assert seen == ["qwen3.7-flash"]


def test_circuit_open_uses_the_fallback_immediately(monkeypatch):
    seen: list[str] = []

    def fake_once(model_name: str, **kwargs):
        seen.append(model_name)
        if len(seen) == 1:
            raise ProviderError("qwen", model_name, "circuit_open", retry_after_seconds=30)
        return ModelResult("fake", model_name, {"tasks": []}, 1, 1, "estimated")

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    result = asyncio.run(calls.call_model_async(
        "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
        purpose="orchestrator.plan",
    ))

    assert result.body == {"tasks": []}
    assert seen == ["qwen3.7-flash", "deepseek-flash"]


def test_plan_provider_error_uses_the_configured_fallback(monkeypatch):
    seen: list[tuple[str, str]] = []

    def fake_once(model_name: str, **kwargs):
        seen.append((model_name, kwargs["brand"]))
        if len(seen) == 1:
            raise ProviderError("qwen", model_name, "rate_limited")
        return ModelResult("fake", model_name, {"tasks": []}, 1, 1, "estimated")

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    result = asyncio.run(calls.call_model_async(
        "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
        purpose="orchestrator.plan",
    ))

    assert result.body == {"tasks": []}
    assert seen == [("qwen3.7-flash", "qwen"), ("deepseek-flash", "deepseek")]


def test_deepseek_quota_uses_the_configured_fallback(monkeypatch):
    seen: list[tuple[str, str]] = []

    def fake_once(model_name: str, **kwargs):
        seen.append((kwargs["brand"], model_name))
        if kwargs["brand"] == "deepseek":
            raise ProviderError("deepseek", model_name, "quota", status_code=402)
        return ModelResult("fake", model_name, {"ok": True}, 1, 1, "estimated")

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    result = asyncio.run(calls.call_model_async(
        "deepseek-flash", brand="deepseek", kind="response", expect="json", purpose="po.extract",
    ))

    assert result.body == {"ok": True}
    assert seen == [("deepseek", "deepseek-flash"), ("qwen", "qwen3.7-flash")]


def test_qwen_bad_request_does_not_switch_vendor(monkeypatch):
    seen: list[str] = []

    def fake_once(model_name: str, **kwargs):
        seen.append(kwargs["brand"])
        raise ProviderError("qwen", model_name, "bad_request", status_code=400)

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    with pytest.raises(ProviderError):
        asyncio.run(calls.call_model_async(
            "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
            purpose="report.review",
        ))

    assert seen == ["qwen"]


def test_route_events_are_written_to_the_existing_trace(monkeypatch):
    db = _TraceDb()

    monkeypatch.setattr(
        calls,
        "_call_model_once",
        lambda model_name, **kwargs: ModelResult("fake", model_name, {"tasks": []}, 1, 1, "estimated"),
    )
    asyncio.run(calls.call_model_async(
        "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
        purpose="orchestrator.plan", db=db, run_id="run-1", step_id="step-1",
    ))

    assert [event[0] for event in db.events] == ["model.route_selected"]
    assert db.events[0][1]["selected_model"] == "qwen3.7-flash"
    assert db.events[0][1]["trace_id"] == "trace-1"


def test_plan_semantic_errors_stay_with_the_planner(monkeypatch):
    db = _TraceDb()
    calls_seen: list[str] = []

    def fake_once(model_name: str, **kwargs):
        calls_seen.append(model_name)
        return ModelResult(
            "fake", model_name,
            {"tasks": [{"id": "bad", "kind": "unknown", "name": "x"}]},
            1, 1, "estimated",
        )

    monkeypatch.setattr(calls, "_call_model_once", fake_once)
    result = asyncio.run(calls.call_model_async(
        "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
        purpose="orchestrator.plan", db=db, run_id="run-1", step_id="step-1",
    ))

    assert result.body["tasks"][0]["kind"] == "unknown"
    assert calls_seen == ["qwen3.7-flash"]
    assert not any(event[0] == "model.quality_gate_failed" for event in db.events)
    assert not any(event[0] == "model.route_fallback" for event in db.events)


def test_plan_route_returns_the_first_json_object(db, monkeypatch):
    policy = policy_for("orchestrator.plan")
    assert policy is not None
    assert policy.quality_gate == "response_parsed"
    assert "invalid_json" not in policy.fallback_on
    run, _created = db.create_agent_run("dist-1", "u-a", "chat", "route-quality", {"message": "hi"})
    assert db.claim_chat_turn(run["id"], "worker-test", utcnow() + timedelta(minutes=5)) is not None
    step = db.insert_step(run["id"], "model", "model", {})
    parsed = qwen_json(
        system="plan",
        messages=[{"role": "user", "content": "hi"}],
        client=_ScriptedChat([
            {"tasks": [{"id": "bad", "kind": "unknown", "name": "x"}]},
            {"tasks": []},
        ]),
        db=db, run_id=run["id"], step_id=step["id"], purpose="orchestrator.plan",
    )

    assert parsed["tasks"][0]["id"] == "bad"
    types = [event["event_type"] for event in db.run_trace("dist-1", run["id"])["events"]]
    assert types.count("model.completed") == 1
    assert "model.route_fallback" not in types


def test_contract_extract_route_covers_one_call_per_chunk():
    # 阅读按选出的块逐节抽取，默认 4 次 / 1200 token 会在长协议的第 5 节拒绝。
    policy = policy_for("contract.extract")
    assert policy is not None
    assert policy.max_model_calls >= 10
    assert policy.max_tokens >= 8_000


def test_report_route_allows_a_full_report_worth_of_calls():
    # Catch-all still covers a full report if a call forgets a graded purpose.
    policy = policy_for("report")
    assert policy is not None
    assert policy.max_model_calls >= 12
    assert policy.max_tokens >= 16_000
    write = policy_for("report.write")
    review = policy_for("report.review")
    optional = policy_for("report.optional")
    assert write is not None and write.max_model_calls == 14
    assert review is not None and review.max_model_calls == 10
    assert review.primary.model == "qwen3.7-flash"
    assert review.fallbacks[0].model == "deepseek-flash"
    revise = policy_for("report.revise")
    assert revise is not None and revise.primary.model == "deepseek-flash"
    assert revise.fallbacks[0].model == "qwen3.7-flash"
    assert revise.max_model_calls == 6
    assert optional is not None and optional.max_model_calls == 14


def _carried(response: object) -> SimpleNamespace:
    return SimpleNamespace(response=response, client=SimpleNamespace(), tool_alias={})


def _good_body(expect: str) -> object:
    if expect == "tools":
        message = SimpleNamespace(content="ok", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])
    if expect == "text":
        return "hello"
    return {"ok": True}


@pytest.mark.parametrize(
    ("expect", "bad"),
    [
        ("json", SimpleNamespace(choices=[])),
        ("text", SimpleNamespace(choices=[SimpleNamespace(message=None)])),
        ("tools", SimpleNamespace(choices=[SimpleNamespace()])),
    ],
    ids=["empty-choices", "message-none", "tools-missing-message"],
)
def test_unusable_vendor_body_is_bad_response_and_switches_model(monkeypatch, expect, bad):
    with pytest.raises(ClassifiedError) as caught:
        calls._interpret(expect, bad)
    assert classify(caught.value).name == "bad_response"
    assert caught.value.code == "PROVIDER_BAD_RESPONSE"

    seen: list[tuple[str, str]] = []

    def fake_invoke(**kwargs):
        seen.append((kwargs["brand"], kwargs["model_name"]))
        if len(seen) == 1:
            return _carried(bad)
        return _carried(_good_body(expect))

    monkeypatch.setattr(calls, "_invoke", fake_invoke)
    result = asyncio.run(calls.call_model_async(
        "qwen3.7-flash", brand="qwen", kind="chat_completion", expect=expect,
        purpose="orchestrator.plan",
    ))

    assert seen == [("qwen", "qwen3.7-flash"), ("deepseek", "deepseek-flash")]
    if expect == "json":
        assert result.body == {"ok": True}
    elif expect == "text":
        assert result.body == "hello"


def test_json_syntax_failure_stays_invalid_json():
    raw = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not-json"))])
    with pytest.raises(calls.ModelOutputError):
        calls._interpret("json", raw)
