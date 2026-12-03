"""原始供应商异常分类、禁用 SDK 隐式重试与 Redis 熔断。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from backend.llm import calls
from backend.llm.calls import ModelCapacityExceeded
from backend.llm.client import DeepSeekClient, GLMClient, QwenClient
from backend.redis_store import client
from backend.resilience import (
    ProviderError,
    classify,
    observe_error,
    parse_retry_after,
    redact,
    safe_text,
    to_error_json,
    tool_error_result,
)
from backend.resilience.breaker import CircuitTicket, acquire, record_failure, release


def test_parse_retry_after_seconds():
    assert parse_retry_after("12") == 12.0
    assert parse_retry_after(" 0 ") == 0.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("nope") is None


def test_parse_retry_after_http_date():
    when = datetime.now(UTC) + timedelta(seconds=30)
    header = when.strftime("%a, %d %b %Y %H:%M:%S GMT")
    seconds = parse_retry_after(header)
    assert seconds is not None
    assert 20 <= seconds <= 35


def _http(status: int, *, headers: dict | None = None, text: str = "") -> Exception:
    exc = RuntimeError(text or f"HTTP {status}")
    exc.status_code = status  # type: ignore[attr-defined]
    exc.response = SimpleNamespace(status_code=status, headers=headers or {}, text=text)  # type: ignore[attr-defined]
    return exc


def _observed(exc, *, provider, model):
    result = observe_error(exc, boundary="provider", provider=provider, model=model)
    assert result is exc
    return result


def test_http_429_maps_retry_after():
    err = _observed(
        _http(429, headers={"Retry-After": "12", "X-Request-Id": "req-1"}),
        provider="qwen",
        model="qwen3.7-flash",
    )
    assert err is not None
    assert classify(err).name == "rate_limited"
    assert classify(err).retryable is True
    assert err.status_code == 429
    assert to_error_json(err)["retry_after_seconds"] == 12
    assert to_error_json(err)["request_id"] == "req-1"
    assert classify(err).code == "PROVIDER_RATE_LIMITED"


def test_http_401_is_not_retryable():
    err = _observed(
        _http(401, text="no"),
        provider="deepseek",
        model="deepseek-flash",
    )
    assert err is not None
    assert classify(err).name == "authentication"
    assert classify(err).retryable is False


def test_timeout_exception_is_retryable():
    err = _observed(
        TimeoutError("read timed out"),
        provider="qwen",
        model="qwen3.7-flash",
    )
    assert classify(err).name == "timeout"
    assert classify(err).retryable is True
    assert to_error_json(err)["exc_type"] == "TimeoutError"
    assert "read timed out" in to_error_json(err)["message"]


def test_unrecognized_sdk_error_is_not_wrapped():
    assert classify(_observed(
        RuntimeError("stream closed mid-chunk"),
        provider="qwen",
        model="qwen3.7-flash",
    )).name == "unknown"


def test_async_generator_typeerror_is_not_wrapped():
    assert classify(_observed(
        TypeError("'async_generator' object is not iterable"),
        provider="qwen",
        model="qwen3.7-flash",
    )).name == "unknown"


def test_running_event_loop_is_not_wrapped():
    assert classify(_observed(
        RuntimeError("This event loop is already running"),
        provider="deepseek",
        model="deepseek-flash",
    )).name == "unknown"


def test_closed_event_loop_is_not_wrapped():
    assert classify(_observed(
        RuntimeError("Event loop is closed"),
        provider="qwen",
        model="qwen3.7-flash",
    )).name == "unknown"


def test_kind_decides_retry_from_the_policy_table():
    opened = ProviderError("qwen", "qwen3.7-flash", "circuit_open", retry_after_seconds=30)
    assert opened.retryable is False
    assert opened.code == "PROVIDER_CIRCUIT_OPEN"
    limited = ProviderError("qwen", "qwen3.7-flash", "rate_limited")
    assert classify(limited).retryable is True


def _sdk_timeout_seconds(client) -> float:
    value = client._client.timeout
    if isinstance(value, (int, float)):
        return float(value)
    return float(value.read)


def test_openai_compatible_clients_disable_sdk_retries(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("GLM_BASE_URL", "https://glm.example/v1")
    monkeypatch.setenv("GLM_API_KEY", "glm-key")
    monkeypatch.setenv("QWEN_BASE_URL", "https://qwen.example/v1")
    monkeypatch.setenv("QWEN_API_KEY", "qwen-key")
    assert DeepSeekClient()._client.max_retries == 0
    assert GLMClient()._client.max_retries == 0
    assert QwenClient()._client.max_retries == 0


def test_deepseek_sdk_timeout_does_not_exceed_the_wait(monkeypatch):
    from backend.config import vendor_http_timeout
    from backend.llm.calls import deepseek_total_timeout_seconds

    monkeypatch.delenv("KA_ACCOUNT_DEEPSEEK_TIMEOUT_SECONDS", raising=False)
    assert vendor_http_timeout("deepseek") <= deepseek_total_timeout_seconds()
    monkeypatch.setenv("KA_ACCOUNT_DEEPSEEK_TIMEOUT_SECONDS", "12")
    assert vendor_http_timeout("deepseek") <= deepseek_total_timeout_seconds()


def test_deepseek_and_glm_sdk_timeout_is_thirty_seconds_not_two_hours(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("GLM_BASE_URL", "https://glm.example/v1")
    monkeypatch.setenv("GLM_API_KEY", "glm-key")
    monkeypatch.setenv("QWEN_BASE_URL", "https://qwen.example/v1")
    monkeypatch.setenv("QWEN_API_KEY", "qwen-key")
    assert _sdk_timeout_seconds(DeepSeekClient()) == 30
    assert _sdk_timeout_seconds(GLMClient()) == 30
    # Qwen's stream is bounded in `_call_qwen`; the SDK stays at LLMSettings.timeout.
    assert _sdk_timeout_seconds(QwenClient()) == 7200


def test_translate_maps_status_codes():
    class _HTTP(Exception):
        def __init__(self, status: int) -> None:
            self.status_code = status
            self.response = type("R", (), {"headers": {"Retry-After": "8"}, "status_code": status})()

    limited = _observed(_HTTP(429), provider="qwen", model="qwen3.7-flash")
    assert classify(limited).name == "rate_limited"
    assert to_error_json(limited)["retry_after_seconds"] == 8
    server = _observed(_HTTP(503), provider="qwen", model="qwen3.7-flash")
    assert classify(server).name == "server_error"
    assert classify(server).retryable is True


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (402, "quota"),
        (429, "rate_limited"),
        (408, "timeout"),
        (500, "server_error"),
        (503, "server_error"),
        (401, "authentication"),
        (403, "authentication"),
        (400, "bad_request"),
        (422, "bad_request"),
        (302, "bad_response"),
    ],
)
def test_classify_status(status, kind):
    assert classify(_observed(_http(status), provider="test", model="test")).name == kind


def test_402_is_quota_and_not_retryable():
    err = _observed(
        _http(402, text="Insufficient Balance"),
        provider="deepseek",
        model="deepseek-flash",
    )
    assert err is not None
    assert classify(err).name == "quota"
    assert classify(err).code == "PROVIDER_QUOTA"
    assert classify(err).retryable is False
    assert to_error_json(err)["body"] == "Insufficient Balance"


def test_mcp_error_timeout_and_parse_error_declare_kinds():
    from mcp.shared.exceptions import MCPError

    from backend.mcp.runtime import _translate_mcp

    timed = _translate_mcp(MCPError(-32001, "timed out"), server="socialcrawl")
    assert classify(timed).name == "timeout"
    parsed = _translate_mcp(MCPError(-32700, "parse error"), server="socialcrawl")
    assert classify(parsed).name == "bad_response"


def test_redact_strips_credentials():
    raw = (
        "Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz "
        "api_key=secret-value api-key=other"
    )
    cleaned = redact(raw)
    assert "sk-" not in cleaned
    assert "secret-value" not in cleaned
    assert "other" not in cleaned
    assert "[redacted]" in cleaned


def test_safe_text_redacts_urls_query_params_and_a_key_cut_by_the_limit():
    raw = "see https://user:pass@host/v1?api_key=supersecret&x=1 Bearer tok sk-abcdefghij"
    cleaned = safe_text(raw)
    assert "user:pass" not in cleaned
    assert "supersecret" not in cleaned
    assert "sk-" not in cleaned
    # 先截到 500 时，sk- 后面剩不到 8 个字符，规则匹配不上，半截会漏出去。
    secret = ("a" * 492) + "sk-abcdefghij"
    assert "sk-" in secret[:500]
    assert "sk-" in redact(secret[:500])
    assert "sk-" not in safe_text(secret, limit=500)
    assert len(safe_text(secret, limit=500)) <= 500


def test_error_exits_hide_secrets():
    from backend.mcp.runtime import mcp_call_result

    secret = "https://user:pass@host/v1?api_key=supersecret Bearer tok sk-abcdefghij"
    err = RuntimeError(secret)
    err.cause = "?token=plaintext-token"  # type: ignore[attr-defined]
    stored = to_error_json(err)
    blob = " ".join(str(stored.get(key) or "") for key in ("message", "cause", "traceback"))
    assert "supersecret" not in blob
    assert "user:pass" not in blob
    assert "sk-" not in blob
    assert "plaintext-token" not in blob
    tool = tool_error_result(err)
    assert "supersecret" not in tool["error"]
    assert "user:pass" not in tool["error_json"]["message"]
    mcp = mcp_call_result("MCP error -32000: " + secret, is_error=True)
    assert "supersecret" not in mcp["error"]
    assert "user:pass" not in mcp["error_json"]["message"]


def test_fail_log_hides_secrets(caplog, monkeypatch):
    import logging

    secret = "https://user:pass@host/v1?api_key=supersecret sk-abcdefghij"
    err = RuntimeError(secret)

    def _tokens(*_args, **_kwargs):
        return 0, 0, "estimated", {
            "cache_hit_tokens": None, "cache_miss_tokens": None, "cache_creation_tokens": None,
        }

    monkeypatch.setattr(calls, "_tokens", _tokens)
    monkeypatch.setattr(calls, "_save", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(calls, "_note", lambda *_args, **_kwargs: None)
    ledger = calls._Ledger(
        db=object(), run_id="r", step_id="s", org_id="o", trace_id="t", purpose="p",
    )
    caplog.set_level(logging.ERROR)
    calls._fail(
        ledger, brand="qwen", model_name="qwen3.7-flash", system="", messages=[],
        schema=None, tools=None, client=object(), started=0, error=err, purpose="p", cause=err,
    )
    assert "supersecret" not in caplog.text
    assert "user:pass" not in caplog.text
    assert "sk-" not in caplog.text


def test_provider_code_is_recorded_and_not_used_to_classify():
    request = __import__("httpx").Request("GET", "https://example.invalid")
    response = __import__("httpx").Response(
        400,
        json={"error": {"code": "Arrearage", "type": "balance"}},
        request=request,
    )
    exc = __import__("httpx").HTTPStatusError("arrearage", request=request, response=response)
    err = _observed(exc, provider="qwen", model="qwen3.7-flash")
    stored = to_error_json(err)
    assert stored["provider_code"] == "Arrearage"
    assert stored["kind"] == "bad_request"


def test_body_is_redacted_and_capped_at_500_characters():
    secret = "sk-" + ("a" * 20)
    err = _observed(
        _http(500, text=secret + " " + ("x" * 600)),
        provider="qwen",
        model="qwen3.7-flash",
    )
    assert err is not None
    assert to_error_json(err)["body"] is not None
    assert len(to_error_json(err)["body"]) == 500
    assert "sk-" not in to_error_json(err)["body"]


def test_missing_response_text_leaves_body_empty():
    class _Broken:
        status_code = 500

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        @property
        def text(self) -> str:
            raise RuntimeError("unread")

    broken = _Broken()
    exc = RuntimeError("unread")
    exc.status_code = broken.status_code  # type: ignore[attr-defined]
    exc.response = broken  # type: ignore[attr-defined]
    err = _observed(exc, provider="qwen", model="qwen3.7-flash")
    assert err is not None
    assert to_error_json(err)["body"] is None
    assert classify(err).name == "server_error"


def test_content_filter_code_is_reserved():
    assert ProviderError("qwen", "qwen3.7-flash", "content_filter").code == "PROVIDER_CONTENT_FILTER"


def test_transport_errors_without_a_status_use_the_class_mro():
    # 库里没有存过真实响应体。这些对象是构造出来的，source 记为 synthetic。
    import ssl

    import httpx
    from openai import APIConnectionError, APITimeoutError

    request = httpx.Request("POST", "https://example.invalid/v1")
    cases = [
        (httpx.ReadError("read"), "network"),
        (httpx.RemoteProtocolError("protocol"), "network"),
        (httpx.PoolTimeout("pool"), "timeout"),
        (ssl.SSLEOFError("eof"), "network"),
        (ConnectionResetError("reset"), "network"),
        (APIConnectionError(message="down", request=request), "network"),
        (APITimeoutError(request), "timeout"),
    ]
    for exc, kind in cases:
        err = _observed(exc, provider="deepseek", model="deepseek-flash")
        assert classify(err).name == kind, type(exc).__name__
        assert to_error_json(err)["body"] is None


def test_status_on_the_exception_wins_over_its_class_name():
    import httpx

    request = httpx.Request("GET", "https://example.invalid")
    response = httpx.Response(402, text="Insufficient Balance sk-abcdefghijklmnopqrstuvwxyz", request=request)
    exc = httpx.HTTPStatusError("balance", request=request, response=response)
    err = _observed(exc, provider="deepseek", model="deepseek-flash")
    assert classify(err).name == "quota"
    assert to_error_json(err)["status"] == 402
    assert to_error_json(err)["body"] is not None
    assert "sk-" not in to_error_json(err)["body"]
    assert "Insufficient Balance" in to_error_json(err)["body"]


def _reset_circuit(brand):
    client().delete(*[f"circuit:{brand}:{suffix}" for suffix in ("failures", "open", "probe", "epoch")])


def test_circuit_opens_after_consecutive_vendor_failures_and_allows_one_probe(monkeypatch):
    brand = f"test-{uuid.uuid4().hex}"
    monkeypatch.setenv("KA_ACCOUNT_CIRCUIT_FAILURES", "5")
    monkeypatch.setenv("KA_ACCOUNT_CIRCUIT_COOLDOWN_SECONDS", "30")
    try:
        for _ in range(5):
            record_failure(acquire(brand))
        closed = acquire(brand)
        assert closed.allowed is False
        assert closed.retry_after_seconds is not None
        _reset_circuit(brand)
        opened = acquire(brand)
        assert opened.allowed is True
        for _ in range(5):
            record_failure(acquire(brand))
        from backend.redis_store import client
        client().delete(f"circuit:{brand}:open")
        first = acquire(brand)
        second = acquire(brand)
        assert first.allowed is True and first.probing is True
        assert second.allowed is False
        release(first)
    finally:
        _reset_circuit(brand)


def _arm_half_open(brand: str, monkeypatch) -> None:
    monkeypatch.setenv("KA_ACCOUNT_CIRCUIT_FAILURES", "5")
    monkeypatch.setenv("KA_ACCOUNT_CIRCUIT_COOLDOWN_SECONDS", "30")
    for _ in range(5):
        record_failure(acquire(brand))
    client().delete(f"circuit:{brand}:open")


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("local fault"),
        ProviderError("qwen", "qwen3.7-flash", "bad_request"),
        ProviderError("qwen", "qwen3.7-flash", "authentication"),
    ],
    ids=["unknown", "bad_request", "authentication"],
)
def test_probe_outside_the_breaker_lets_the_next_request_probe(monkeypatch, error):
    brand = f"test-{uuid.uuid4().hex}"
    try:
        _arm_half_open(brand, monkeypatch)
        ticket = acquire(brand)
        assert ticket.probing is True
        calls._record_breaker(brand, error, ticket)
        nxt = acquire(brand)
        assert nxt.allowed is True and nxt.probing is True
        assert int(client().get(f"circuit:{brand}:failures") or 0) == 5
        release(nxt)
    finally:
        _reset_circuit(brand)


def test_non_probe_failure_does_not_drop_another_holders_probe(monkeypatch):
    brand = f"test-{uuid.uuid4().hex}"
    try:
        _arm_half_open(brand, monkeypatch)
        holder = acquire(brand)
        assert holder.probing is True
        for error in (
            RuntimeError("local fault"),
            ProviderError(brand, "m", "bad_request"),
            ProviderError(brand, "m", "authentication"),
        ):
            bystander = CircuitTicket(brand=brand, allowed=True, probing=False)
            calls._record_breaker(brand, error, bystander)
        blocked = acquire(brand)
        assert blocked.allowed is False
        assert client().get(f"circuit:{brand}:probe") is not None
        release(holder)
    finally:
        _reset_circuit(brand)


def test_cancelled_probe_lets_the_next_request_probe(monkeypatch):
    brand = f"test-{uuid.uuid4().hex}"

    class _Held:
        lost = False

        def release(self) -> None:
            return None

    async def boom(**_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(calls, "acquire_model", lambda _brand: _Held())
    monkeypatch.setattr(calls, "client_for", lambda _brand, injected: injected)
    monkeypatch.setattr(calls, "_invoke", boom)
    try:
        _arm_half_open(brand, monkeypatch)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(calls._call_model_once(
                "qwen3.7-flash", brand=brand, kind="chat_completion", client=object(),
            ))
        nxt = acquire(brand)
        assert nxt.allowed is True and nxt.probing is True
        release(nxt)
    finally:
        _reset_circuit(brand)


def test_lost_model_lease_releases_the_probe(monkeypatch):
    brand = f"test-{uuid.uuid4().hex}"
    monkeypatch.setattr(calls, "client_for", lambda _brand, injected: injected or SimpleNamespace())
    monkeypatch.setattr(
        calls, "acquire_model", lambda _brand: SimpleNamespace(lost=True, release=lambda: None),
    )

    async def ok(**_kwargs):
        return SimpleNamespace()

    monkeypatch.setattr(calls, "_invoke", ok)
    try:
        _arm_half_open(brand, monkeypatch)
        with pytest.raises(ModelCapacityExceeded):
            asyncio.run(calls._call_model_once(
                "qwen3.7-flash", brand=brand, kind="chat_completion", client=SimpleNamespace(),
            ))
        nxt = acquire(brand)
        assert nxt.allowed is True and nxt.probing is True
        assert int(client().get(f"circuit:{brand}:failures") or 0) == 5
        release(nxt)
    finally:
        _reset_circuit(brand)


@pytest.mark.parametrize(
    ("message", "exc_type", "match"),
    [
        ("'async_generator' object is not iterable", TypeError, "async_generator"),
        ("Event loop is closed", RuntimeError, "Event loop is closed"),
    ],
)
def test_unrecognized_qwen_error_is_unknown_on_the_model_call(db, monkeypatch, message, exc_type, match):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.llm.client import QwenClient
    from backend.resilience import breaker
    from backend.resilience.breaker import CircuitTicket

    monkeypatch.setenv("QWEN_BASE_URL", "https://qwen.example/v1")
    monkeypatch.setenv("QWEN_API_KEY", "qwen-key")
    run, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", f"unknown-{exc_type.__name__}", {"message": "hi"},
    )
    assert db.claim_chat_turn(run["id"], "worker-test", utcnow() + timedelta(minutes=5)) is not None
    step = db.insert_step(run["id"], "model", "model", {})
    seen: list[str] = []
    recorded: list[str] = []

    async def raise_vendor_fault(**_kwargs):
        seen.append("call")
        raise exc_type(message)

    monkeypatch.setattr(calls, "_invoke", raise_vendor_fault)
    monkeypatch.setattr(breaker, "acquire", lambda brand: CircuitTicket(brand=brand, allowed=True))
    monkeypatch.setattr(breaker, "record_failure", lambda brand: recorded.append(brand))
    with pytest.raises(exc_type, match=match):
        asyncio.run(calls.call_model_async(
            "qwen3.7-flash", brand="qwen", kind="chat_completion", expect="json",
            client=QwenClient(), db=db, run_id=run["id"], step_id=step["id"],
            purpose="orchestrator.plan",
        ))

    assert seen == ["call"]
    assert recorded == []
    rows = db.run_trace("dist-1", run["id"])["model_calls"]
    assert len(rows) == 1
    error = rows[0]["error_json"]
    assert error["code"] == "UNKNOWN"
    assert error["exc_type"] == exc_type.__name__
    assert "raise_vendor_fault" in error["traceback"]
