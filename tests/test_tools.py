"""Tools return a typed envelope. Translate uses the official Qwen path; search does not hit the network."""

from __future__ import annotations

import asyncio
import json

import pytest

from backend.llm import AssistantTurn, FakeLLM, ToolCall
from backend.tools import SCHEMAS, TOOLS
from backend.tools.exchange_rate import quote
from backend.tools.exchange_rate import run as fx_run
from backend.tools.lang_translate import run as translate_run
from backend.tools.send_email import MailError
from backend.tools.send_email import run as email_run
from backend.tools.send_email import send as email_send
from backend.tools.web_search import run as search_run
from backend.tools.web_search import search
from tests.support.react_tools import run_tool_calls


class _School:
    def __init__(self, text: str):
        self.calls: list[dict] = []
        self.text = text

    def chat_completion(self, model, messages, stream=False, max_tokens=None, temperature=None):
        self.calls.append({"model": model, "messages": messages, "temperature": temperature})
        return {"choices": [{"message": {"content": self.text}}]}


def _school(monkeypatch, text: str) -> _School:
    client = _School(text)
    monkeypatch.setattr("backend.llm.client.qwen_client", lambda: client)
    return client


def test_translate_returns_only_the_model_text(monkeypatch):
    school = _school(monkeypatch, "ten cases of fish oil")
    out = asyncio.run(translate_run({"text": "10 箱鱼油", "target_language": "English"}, llm=FakeLLM()))
    assert out == {"ok": True, "data": {"translation": "ten cases of fish oil"}, "error": None}
    assert school.calls[0]["model"] == "qwen3.7-flash"
    assert "10 箱鱼油" in school.calls[0]["messages"][1]["content"]


def test_translate_accepts_target_as_the_language(monkeypatch):
    school = _school(monkeypatch, "Hello")
    out = asyncio.run(translate_run({"text": "你好", "target": "en"}, llm=FakeLLM()))
    assert out["ok"] is True and out["data"]["translation"] == "Hello"
    assert "目标语言：en" in school.calls[0]["messages"][1]["content"]


def test_translate_rejects_an_empty_request():
    assert asyncio.run(translate_run({"text": "  "}, llm=FakeLLM()))["ok"] is False
    with pytest.raises(ValueError, match="text required when source is message"):
        asyncio.run(translate_run({"target_language": "English", "source": "message"}, llm=FakeLLM()))


def test_translate_uses_the_last_assistant_turn_when_asked(monkeypatch):
    school = _school(monkeypatch, "Order placed.")
    ctx = {"history": [
        {"role": "user", "content": "10 cases"},
        {"role": "assistant", "content": "已下单。"},
    ]}
    out = asyncio.run(translate_run({"target_language": "English", "source": "last_assistant"}, llm=FakeLLM(), context=ctx))
    assert out["ok"] and "已下单。" in school.calls[0]["messages"][1]["content"]


def test_translate_uses_the_session_report_and_fails_if_missing(monkeypatch):
    school = _school(monkeypatch, "Sales were flat.")
    out = asyncio.run(translate_run(
        {"target_language": "English", "source": "report"},
        llm=FakeLLM(),
        context={"last_report": "本月销量持平。"},
    ))
    assert out["ok"] and "本月销量持平。" in school.calls[0]["messages"][1]["content"]
    with pytest.raises(ValueError, match="no report"):
        asyncio.run(translate_run({"target_language": "English", "source": "report"}, llm=FakeLLM(), context={}))


def test_web_search_parses_open_websearch_pages(monkeypatch):
    payload = {
        "status": "ok",
        "data": {"results": [
            {
                "title": "Nordic Beauty",
                "description": "Distributor in Stockholm",
                "url": "https://example.com",
                "engine": "baidu",
            },
            "skip-me",
        ]},
        "error": None,
    }
    seen: list = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(payload).encode()

    def fake_open(req, timeout=0):
        seen.append((req.full_url, json.loads(req.data.decode()), timeout))
        return _Resp()

    monkeypatch.setenv("WEB_SEARCH_URL", "http://web-search:3210")
    monkeypatch.setattr("urllib.request.urlopen", fake_open)
    rows = search("Nordic Beauty")
    assert rows == [{"title": "Nordic Beauty", "snippet": "Distributor in Stockholm", "url": "https://example.com"}]
    assert seen[0][0] == "http://web-search:3210/search"
    assert seen[0][1] == {
        "query": "Nordic Beauty", "limit": 5, "engines": ["baidu", "bing"], "searchMode": "request",
    }
    assert search_run({"query": "Nordic Beauty"})["ok"] is True


def test_web_search_empty_results_are_success(monkeypatch):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps({"status": "ok", "data": {"results": []}, "error": None}).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _Resp())
    assert search("nothing") == []
    assert search_run({"query": "nothing"}) == {"ok": True, "data": {"results": []}, "error": None}


def test_web_search_403_is_a_permanent_provider_error(monkeypatch):
    import io
    import urllib.error

    monkeypatch.setenv("WEB_SEARCH_URL", "http://web-search:3210")

    def boom(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "http://web-search:3210/search", 403, "Forbidden", hdrs=None,
            fp=io.BytesIO(b'{"status":"error"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", boom)
    out = search_run({"query": "红牛"})
    assert out["ok"] is False
    assert out["code"] == "PROVIDER_AUTHENTICATION"
    assert out["error_json"]["kind"] == "authentication"
    assert "403" in out["error"]
    assert out["error_json"]["provider"] == "web-search"


def test_web_search_requires_a_url(monkeypatch):
    from backend.resilience import ClassifiedError, classify
    from backend.tools import web_search as web_search_mod

    monkeypatch.delenv("WEB_SEARCH_URL", raising=False)
    with pytest.raises(ClassifiedError, match="WEB_SEARCH_URL") as caught:
        search("红牛", base_url="")
    assert classify(caught.value).name == "config"
    assert caught.value.code == "CONFIG"

    monkeypatch.setattr(web_search_mod, "DEFAULT_URL", "")
    out = search_run({"query": "红牛"})
    assert out["ok"] is False
    assert out["code"] == "CONFIG"
    assert out["error_json"]["kind"] == "config"


def _open_bytes(raw: bytes):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return raw

    return lambda *args, **kwargs: _Resp()


@pytest.mark.parametrize(
    ("raised", "kind"),
    [
        ("http-403", "authentication"),
        ("http-429", "rate_limited"),
        ("http-500", "server_error"),
        ("http-503", "server_error"),
        ("refused", "network"),
        ("dns", "dns"),
        ("connect-timeout", "timeout"),
        ("read-timeout", "timeout"),
        ("html", "bad_response"),
        ("status-not-ok", "server_error"),
    ],
)
def test_web_search_declares_a_kind_for_each_transport_failure(monkeypatch, raised, kind):
    import io
    import socket
    import urllib.error
    from email.message import Message

    from backend.resilience import classify, to_error_json

    monkeypatch.setenv("WEB_SEARCH_URL", "http://web-search:3210")

    def boom(*_args, **_kwargs):
        if raised == "http-403":
            raise urllib.error.HTTPError(
                "http://web-search:3210/search", 403, "Forbidden", hdrs=None,
                fp=io.BytesIO(b'{"status":"error","note":"Bearer secret-token"}'),
            )
        if raised == "http-429":
            headers = Message()
            headers["Retry-After"] = "12"
            raise urllib.error.HTTPError(
                "http://web-search:3210/search", 429, "Slow", hdrs=headers, fp=io.BytesIO(b"wait"),
            )
        if raised == "http-500":
            raise urllib.error.HTTPError(
                "http://web-search:3210/search", 500, "Down", hdrs=None, fp=io.BytesIO(b"down"),
            )
        if raised == "http-503":
            raise urllib.error.HTTPError(
                "http://web-search:3210/search", 503, "Down", hdrs=None, fp=io.BytesIO(b"down"),
            )
        if raised == "dns":
            raise urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "Name or service not known"))
        if raised == "refused":
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        if raised == "connect-timeout":
            # socket.timeout 在 3.10+ 就是 TimeoutError。URLError 的 reason 走超时分支。
            raise urllib.error.URLError(TimeoutError("timed out"))
        if raised == "read-timeout":
            raise TimeoutError("read timed out")
        raise AssertionError(raised)

    if raised == "html":
        monkeypatch.setattr("urllib.request.urlopen", _open_bytes(b"<html>not json</html>"))
    elif raised == "status-not-ok":
        monkeypatch.setattr("urllib.request.urlopen", _open_bytes(b'{"status":"error"}'))
    else:
        monkeypatch.setattr("urllib.request.urlopen", boom)

    with pytest.raises(Exception) as caught:
        search("红牛")
    assert classify(caught.value).name == kind
    if raised == "http-429":
        assert to_error_json(caught.value)["retry_after_seconds"] == 12
    if raised == "http-403":
        assert to_error_json(caught.value)["body"] is not None
        assert "secret-token" not in to_error_json(caught.value)["body"]
        assert "[redacted]" in to_error_json(caught.value)["body"]

    out = search_run({"query": "红牛"})
    assert out["ok"] is False
    assert out["code"] == classify(caught.value).code
    assert out["error_json"]["kind"] == kind


def test_orchestrator_runs_translate_then_answers(monkeypatch):
    school = _school(monkeypatch, "ten cases of fish oil")
    llm = FakeLLM(
        tool_replies=[
            AssistantTurn(tool_calls=[ToolCall(
                id="call_1", name="translate",
                arguments={"text": "10 箱鱼油", "target_language": "English"},
            )]),
            AssistantTurn(content="ten cases of fish oil"),
        ],
    )
    reply = run_tool_calls(llm, text="把这句话译成英语：10 箱鱼油", history=[], include_mcp=False)
    assert reply == "ten cases of fish oil"
    assert [c["kind"] for c in llm.calls] == ["complete", "complete"]
    assert llm.calls[0]["tools"] == SCHEMAS
    assert school.calls[0]["model"] == "qwen3.7-flash"
    assert "10 箱鱼油" in school.calls[0]["messages"][1]["content"]
    tool_turn = llm.calls[1]["messages"][-1]
    assert tool_turn["role"] == "tool"
    assert "ten cases of fish oil" in tool_turn["content"]


def test_orchestrator_skips_tools_when_the_model_calls_none():
    assert run_tool_calls(FakeLLM(), text="10 cases of fish oil", history=[], include_mcp=False) is None


def test_web_search_query_borrows_the_previous_topic():
    from backend.services.task_run import _arguments_for

    history = [
        {"role": "user", "content": "那改成查上海的天气吧"},
        {"role": "assistant", "content": "需要我用 web_search 吗"},
    ]
    echoed = _arguments_for(
        {"name": "web_search", "message": "可以，用web_search吧", "input": {"query": "可以，用web_search吧"}},
        history,
    )
    assert echoed["query"] == "那改成查上海的天气吧"
    empty = _arguments_for(
        {"name": "web_search", "message": "可以，用web_search吧", "input": {}},
        history,
    )
    assert empty["query"] == "那改成查上海的天气吧"
    planned = _arguments_for(
        {"name": "web_search", "message": "可以，用web_search吧", "input": {"query": "上海近期天气"}},
        history,
    )
    assert planned["query"] == "上海近期天气"
    named = _arguments_for(
        {"name": "web_search", "message": "查上海天气", "input": {"query": "查上海天气"}},
        [],
    )
    assert named["query"] == "查上海天气"


def test_message_is_copied_only_when_the_schema_declares_it():
    from backend.services.task_run import _arguments_for

    social = {
        "type": "object",
        "properties": {
            "task": {"type": "string"},
            "platform": {"type": "string"},
            "limit": {"type": "integer"},
        },
        "required": ["task"],
    }
    sent = _arguments_for(
        {
            "name": "socialcrawl_find",
            "message": "查一下这个品牌的领英",
            "input": {"task": "brand linkedin", "platform": "linkedin"},
        },
        [],
        social,
    )
    assert sent == {"task": "brand linkedin", "platform": "linkedin"}
    empty = _arguments_for(
        {"name": "socialcrawl_find", "message": "查一下这个品牌的领英", "input": {}},
        [],
        social,
    )
    assert empty == {}
    asked = _arguments_for(
        {"name": "data.query", "message": "9月采购多少", "input": {}},
        [],
        {"type": "object", "properties": {"message": {"type": "string"}}},
    )
    assert asked["message"] == "9月采购多少"


def test_tools_registry_names():
    names = [s["function"]["name"] for s in SCHEMAS]
    assert names == list(TOOLS)
    assert set(TOOLS) == {"web_search", "translate", "exchange_rate", "send_email"}


def test_exchange_rate_normalizes_rmb_and_quotes(monkeypatch):
    from backend.redis_store import fx_drop

    fx_drop("CNY", "EUR")
    payload = {"amount": 1.0, "base": "CNY", "date": "2026-10-14", "rates": {"EUR": 0.13}}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(payload).encode()

    opened: list[object] = []

    def _open(req, timeout=8):
        del timeout
        opened.append(req)
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", _open)
    data = quote("rmb", "eur")
    sent = opened[0]
    assert "api.frankfurter.dev" in sent.full_url
    assert sent.get_header("User-agent") == "KA_Account/1.0"
    assert data["base"] == "CNY" and data["target"] == "EUR" and data["converted"] == 0.13
    assert fx_run({"base_currency": "CNY", "target_currency": "EUR"})["ok"] is True
    assert fx_run({"base_currency": "", "target_currency": "EUR"})["ok"] is False


def _silence_fx_cache(monkeypatch):
    monkeypatch.setattr("backend.redis_store.fx_get", lambda *_a, **_k: None)
    monkeypatch.setattr("backend.redis_store.fx_put", lambda *_a, **_k: None)


def test_exchange_rate_http_failure_keeps_kind(monkeypatch):
    import io
    import urllib.error

    _silence_fx_cache(monkeypatch)

    def boom(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://api.frankfurter.dev/v1/latest", 429, "Slow", hdrs=None, fp=io.BytesIO(b"wait"),
        )

    monkeypatch.setattr("urllib.request.urlopen", boom)
    out = fx_run({"base_currency": "USD", "target_currency": "EUR"})
    assert out["ok"] is False
    assert out["code"] == "PROVIDER_RATE_LIMITED"
    assert out["error_json"]["kind"] == "rate_limited"


def test_exchange_rate_disconnect_timeout_and_bad_body_keep_kind(monkeypatch):
    import urllib.error

    _silence_fx_cache(monkeypatch)

    def refused(*_args, **_kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr("urllib.request.urlopen", refused)
    refused_out = fx_run({"base_currency": "USD", "target_currency": "EUR"})
    assert refused_out["error_json"]["kind"] == "network"

    def timed_out(*_args, **_kwargs):
        raise TimeoutError("read timed out")

    monkeypatch.setattr("urllib.request.urlopen", timed_out)
    assert fx_run({"base_currency": "USD", "target_currency": "EUR"})["error_json"]["kind"] == "timeout"

    class _Html:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b"<html>nope</html>"

    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: _Html())
    assert fx_run({"base_currency": "USD", "target_currency": "EUR"})["error_json"]["kind"] == "bad_response"


def test_exchange_rate_missing_target_is_bad_request(monkeypatch):
    _silence_fx_cache(monkeypatch)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"amount": 1, "base": "USD", "rates": {}}).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: _Resp())
    out = fx_run({"base_currency": "USD", "target_currency": "EUR"})
    assert out["ok"] is False
    assert out["code"] == "PROVIDER_BAD_REQUEST"
    assert out["error_json"]["kind"] == "bad_request"
    assert "no rate for USD->EUR" in out["error"]


def test_send_email_dry_run_and_validation(monkeypatch):
    monkeypatch.setenv("EMAIL_DRY_RUN", "1")
    out = email_run({
        "to": "buyer@example.com",
        "subject": "Quote",
        "body": "10 cases fish oil",
    })
    assert out["ok"] and out["data"]["dry_run"] is True and out["data"]["to"] == "buyer@example.com"
    with pytest.raises(MailError) as bad_address:
        email_run({"to": "not-an-email", "subject": "x", "body": "y"})
    assert bad_address.value.code == "TOOL_VALIDATION_ERROR"
    with pytest.raises(MailError) as empty_subject:
        email_run({"to": "a@b.com", "subject": "", "body": "y"})
    assert empty_subject.value.code == "TOOL_VALIDATION_ERROR"
    monkeypatch.delenv("EMAIL_DRY_RUN", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    with pytest.raises(MailError) as missing_smtp:
        email_run({"to": "a@b.com", "subject": "x", "body": "y"})
    assert missing_smtp.value.code == "TOOL_UPSTREAM_ERROR"
    try:
        email_send(to="a@b.com", subject="x", body="y", dry_run=False)
        raise AssertionError("expected SMTP_HOST error")
    except RuntimeError as err:
        assert "SMTP_HOST" in str(err)
