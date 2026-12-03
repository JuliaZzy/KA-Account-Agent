"""原始异常身份、集中识别和诊断记录的回归测试。"""

import asyncio

import httpx
import pytest

from backend.mcp.runtime import _translate_mcp
from backend.resilience import classify, observe_error, registry, to_error_json
from backend.services.tool_execution import execute_tool
from backend.services.tool_registry import Tool


def test_mcp_local_bug_is_unknown_and_keeps_original_identity():
    exc = TypeError("本地实现错误")
    assert _translate_mcp(exc, server="test") is exc
    assert classify(exc).name == "unknown"
    assert not classify(exc).retryable
    assert to_error_json(exc)["provider"] == "mcp:test"


def test_timeout_requires_external_boundary():
    exc = TimeoutError("超时")
    assert classify(exc).name == "unknown"
    assert observe_error(exc, boundary="ocr", provider="glm") is exc
    assert classify(exc).name == "timeout"


def test_registry_extension_is_scoped_by_type_boundary_and_operation(monkeypatch):
    class CustomFailure(Exception):
        pass

    rule = registry.ErrorRule(
        f"{CustomFailure.__module__}.{CustomFailure.__qualname__}", "network",
        frozenset({"tool"}), code="MY_NETWORK", operation="custom.call",
    )
    monkeypatch.setattr(registry, "RULES", (rule,))
    exc = CustomFailure("已确认可重试")
    observe_error(exc, boundary="tool", operation="custom.call")
    assert (classify(exc).name, classify(exc).code) == ("network", "MY_NETWORK")
    observe_error(exc, boundary="tool", operation="another.call")
    assert classify(exc).name == "unknown"
    observe_error(exc, boundary="mcp", operation="custom.call")
    assert classify(exc).name == "unknown"
    same_name = type("CustomFailure", (Exception,), {"__module__": "another.module"})
    assert classify(observe_error(same_name(), boundary="tool", operation="custom.call")).name == "unknown"


def test_http_metadata_and_exception_chain_are_preserved_and_redacted():
    req = httpx.Request("GET", "https://example.invalid")
    response = httpx.Response(503, request=req, text="Bearer secret-token", headers={
        "Retry-After": "12", "X-Request-Id": "request-1",
    })
    cause = ConnectionError("api_key=secret-key")
    exc = httpx.HTTPStatusError("原始消息", request=req, response=response)
    exc.__cause__ = cause
    observe_error(exc, boundary="ocr", provider="glm", model="glm-ocr", operation="document.ocr")
    error = to_error_json(exc)
    assert error["kind"] == "server_error"
    assert error["exc_type"] == "HTTPStatusError"
    assert error["exc_module"] == "httpx"
    assert error["status"] == 503
    assert error["request_id"] == "request-1"
    assert error["retry_after_seconds"] == 12
    assert error["operation"] == "document.ocr"
    assert error["message"] == "原始消息"
    assert error["cause_chain"][0]["type"] == "builtins.ConnectionError"
    assert "secret-token" not in str(error) and "secret-key" not in str(error)


def test_tool_executor_passes_same_native_exception_to_decision():
    exc = httpx.ConnectError("连接失败")
    observe_error(exc, boundary="ocr", provider="glm")

    async def fail(*args, **kwargs):
        raise exc

    tool = Tool(name="ocr", description="测试", fn=fail)
    with pytest.raises(httpx.ConnectError) as caught:
        asyncio.run(execute_tool(tool, {}, {}))
    assert caught.value is exc
    assert to_error_json(caught.value)["kind"] == "network"
