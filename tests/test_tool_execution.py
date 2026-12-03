"""工具边界的结构化失败、超时和同步调用隔离。"""

import asyncio
import threading
import time

import pytest

from backend.resilience import to_error_json
from backend.services.tool_execution import execute_tool
from backend.services.tool_registry import Tool


def tool(fn, **kwargs):
    return Tool(name="web_search", description="测试", fn=fn, **kwargs)


def test_returned_network_failure_reaches_worker_without_losing_details():
    error = {"kind": "network", "code": "PROVIDER_NETWORK", "message": "断连", "cause_type": "ConnectionResetError"}

    def fail(*args, **kwargs):
        return {"ok": False, "error": "断连", "error_json": error}

    with pytest.raises(Exception) as caught:
        asyncio.run(execute_tool(tool(fail), {}, {}))
    assert to_error_json(caught.value) == error


def test_side_effect_failure_is_never_automatically_requeued():
    async def fail(*args, **kwargs):
        raise ConnectionError("结果不确定")

    result = asyncio.run(execute_tool(tool(fail, side_effect=True), {}, {}))
    assert result["ok"] is False
    assert result["error_json"]["exc_type"] == "ConnectionError"


def test_sync_timeout_waits_for_io_exit_and_does_not_block_loop():
    finished = threading.Event()
    ticks = []

    def slow(*args, **kwargs):
        time.sleep(0.04)
        finished.set()
        return {"ok": True}

    async def run():
        async def tick():
            await asyncio.sleep(0.005)
            ticks.append(True)
        ticking = asyncio.create_task(tick())
        result = await execute_tool(tool(slow, side_effect=True, timeout_seconds=0.01), {}, {})
        await ticking
        assert finished.is_set()
        return result

    result = asyncio.run(run())
    assert ticks
    assert result["ok"] is False
    assert result["error_json"]["code"] == "TOOL_TIMEOUT"


def test_unknown_exception_keeps_traceback():
    async def fail(*args, **kwargs):
        raise TypeError("实现错误")

    with pytest.raises(TypeError) as caught:
        asyncio.run(execute_tool(tool(fail), {}, {}))
    error = to_error_json(caught.value)
    assert error["kind"] == "unknown"
    assert "TypeError" in error["traceback"]


def test_reused_side_effect_failure_keeps_complete_diagnostics():
    from types import SimpleNamespace

    from backend.services.task_run import _reused_planned_call, _stored_tool_error

    error = {
        "kind": "authentication", "code": "PROVIDER_AUTHENTICATION", "message": "权限不足",
        "request_id": "request-1", "exc_type": "HTTPStatusError", "status": 403,
        "cause_chain": [{"type": "vendor.AuthError", "message": "拒绝访问"}],
        "traceback": "原始调用堆栈",
    }
    saved = []
    db = SimpleNamespace(finish_step=lambda *args: saved.append(args))
    result = _reused_planned_call(db, "step-2", {"task_id": "mail"}, "send_email", {
        "status": "failed", "error_json": error,
    })
    assert not result["ok"]
    assert _stored_tool_error(result) == error
    assert saved[0][3] == error


@pytest.mark.parametrize("kind", ["network", "timeout", "bad_response", "unknown"])
def test_returned_side_effect_failure_requires_review_too(kind):
    error = {"kind": kind, "code": "MCP_FAILURE", "message": "响应不确定", "request_id": "original"}

    async def returned(*args, **kwargs):
        return {"ok": False, "error_json": error}

    result = asyncio.run(execute_tool(tool(returned, side_effect=True), {}, {}))
    assert result["error_json"]["manual_review"]
    assert result["error_json"]["handling"]["action"] == "manual_review"
    assert result["error_json"]["request_id"] == "original"
