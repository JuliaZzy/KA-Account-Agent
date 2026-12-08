"""MCP config loading and OpenAI schema conversion — no live SocialCrawl process."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import httpx
import pytest

from backend.mcp.runtime import (
    McpHub,
    _expand,
    _expand_env_map,
    _McpServer,
    _translate_mcp,
    load_server_configs,
    mcp_call_result,
    mcp_tool_to_openai_schema,
)
from backend.resilience import ClassifiedError, classify


def test_servers_json_lists_socialcrawl_http():
    cfg = load_server_configs()
    assert "socialcrawl" in cfg
    assert cfg["socialcrawl"]["transport"] == "http"
    assert cfg["socialcrawl"]["url"] == "https://mcp.socialcrawl.dev/mcp"
    assert "Authorization" in (cfg["socialcrawl"].get("headers") or {})


def test_env_expansion(monkeypatch):
    monkeypatch.setenv("SOCIALCRAWL_API_KEY", "sc_test")
    assert _expand("${SOCIALCRAWL_API_KEY}") == "sc_test"
    assert _expand_env_map({"SOCIALCRAWL_API_KEY": "${SOCIALCRAWL_API_KEY}"})["SOCIALCRAWL_API_KEY"] == "sc_test"
    assert _expand_env_map(["SOCIALCRAWL_API_KEY"])["SOCIALCRAWL_API_KEY"] == "sc_test"


def test_mcp_tool_to_openai_schema():
    tool = SimpleNamespace(
        name="socialcrawl_request",
        description="Call any SocialCrawl endpoint",
        inputSchema={
            "type": "object",
            "properties": {"platform": {"type": "string"}, "endpoint": {"type": "string"}},
            "required": ["platform", "endpoint"],
        },
    )
    schema = mcp_tool_to_openai_schema(tool)
    assert schema["type"] == "function"
    assert schema["function"]["name"] == "socialcrawl_request"
    assert schema["function"]["parameters"]["required"] == ["platform", "endpoint"]

    # 当前 SDK 的字段是 input_schema。读不到时不能落成空 properties，否则调用不带 task。
    current = SimpleNamespace(
        name="socialcrawl_find",
        description="find",
        input_schema={
            "type": "object",
            "properties": {"task": {"type": "string"}, "platform": {"type": "string"}},
            "required": ["task"],
        },
    )
    found = mcp_tool_to_openai_schema(current)
    assert set(found["function"]["parameters"]["properties"]) == {"task", "platform"}


def test_mcp_validation_text_is_a_failed_call():
    text = (
        'MCP error -32602: Input validation error: Invalid arguments for tool socialcrawl_find: '
        'Unknown key "message". Allowed keys: task, platform, limit.'
    )
    result = mcp_call_result(text, is_error=False)
    assert result["ok"] is False
    assert result["code"] == "TOOL_VALIDATION_ERROR"
    assert result["error_json"]["kind"] == "bad_request"
    assert result["error_json"]["code"] == "MCP_BAD_REQUEST"
    assert "task" in result["error"]
    upstream = mcp_call_result("MCP error -32000: upstream down", is_error=False)
    assert upstream["code"] == "TOOL_UPSTREAM_ERROR"
    assert upstream["error_json"]["kind"] == "tool_error"
    assert upstream["error_json"]["code"] == "MCP_TOOL_ERROR"
    failed = mcp_call_result("nope", is_error=True)
    assert failed["code"] == "TOOL_UPSTREAM_ERROR"
    assert failed["error_json"]["kind"] == "tool_error"
    assert mcp_call_result('{"title": "ok"}', is_error=False) == {
        "ok": True, "data": {"title": "ok"}, "error": None,
    }


class _RpcError(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(f"rpc {code}")
        self.error = SimpleNamespace(code=code)


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (-32602, "bad_request"),
        (-32601, "bad_request"),
        (-32600, "bad_request"),
        (-32603, "server_error"),
        (-32700, "bad_response"),
        (-32000, "network"),
        (-32001, "timeout"),
        (-32002, "tool_error"),
    ],
)
def test_mcp_rpc_code_declares_a_kind(code, kind):
    translated = _translate_mcp(_RpcError(code), server="socialcrawl")
    assert isinstance(translated, _RpcError)
    assert classify(translated).name == kind
    assert classify(translated).code == f"MCP_{kind.upper()}"


@pytest.mark.parametrize(
    ("status", "kind"),
    [(403, "authentication"), (429, "rate_limited"), (503, "server_error")],
)
def test_mcp_http_status_declares_a_kind(status, kind):
    request = httpx.Request("POST", "https://mcp.example/mcp")
    response = httpx.Response(status, request=request)
    err = httpx.HTTPStatusError("boom", request=request, response=response)
    translated = _translate_mcp(err, server="socialcrawl")
    assert isinstance(translated, (httpx.HTTPStatusError, httpx.ReadTimeout))
    assert classify(translated).name == kind
    assert translated._error_context["provider"] == "mcp:socialcrawl"


def test_mcp_read_timeout_is_timeout():
    translated = _translate_mcp(httpx.ReadTimeout("slow"), server="socialcrawl")
    assert isinstance(translated, (httpx.HTTPStatusError, httpx.ReadTimeout))
    assert classify(translated).name == "timeout"


def test_mcp_server_call_keeps_validation_code(monkeypatch):
    server = _McpServer("socialcrawl", {"transport": "http", "url": "https://mcp.example/mcp"})

    class _Session:
        async def call_tool(self, name, arguments):
            raise _RpcError(-32602)

    async def ready(self):
        self._session = _Session()

    monkeypatch.setattr(_McpServer, "start", ready)
    result = asyncio.run(server.call("find", {}))
    assert result["ok"] is False
    assert result["code"] == "TOOL_VALIDATION_ERROR"
    assert result["error_json"]["kind"] == "bad_request"
    assert result["error_json"]["code"] == "MCP_BAD_REQUEST"


def test_missing_mcp_url_and_command_are_config():
    http_server = _McpServer("h", {"transport": "http", "url": ""})
    with pytest.raises(ClassifiedError) as caught:
        asyncio.run(http_server.start())
    assert classify(caught.value).name == "config"
    assert caught.value.code == "CONFIG"

    stdio_server = _McpServer("s", {"transport": "stdio", "command": ""})
    with pytest.raises(ClassifiedError) as caught:
        asyncio.run(stdio_server.start())
    assert classify(caught.value).name == "config"


def test_mcp_run_timeout_is_classified():
    hub = McpHub(configs={}, start_timeout=1)

    async def hang():
        await asyncio.sleep(30)

    try:
        with pytest.raises(TimeoutError) as caught:
            hub._run(hang(), timeout=0.05)
        assert classify(caught.value).name == "timeout"
        assert classify(caught.value).code == "PROVIDER_TIMEOUT"
    finally:
        hub.close()


def test_call_turns_a_timeout_into_a_tool_result():
    hub = McpHub(configs={}, start_timeout=1)
    hub._ready = True

    class _Slow:
        async def call(self, name, arguments):
            await asyncio.sleep(5)
            return {"ok": True}

    hub._by_tool["echo"] = _Slow()
    original = hub._run

    def fast(coro, *, timeout=None):
        return original(coro, timeout=0.05)

    hub._run = fast
    try:
        result = hub.call("echo", {})
    finally:
        hub.close()
    assert result["ok"] is False
    assert result["code"] == "TOOL_UPSTREAM_ERROR"
    assert result["error_json"]["kind"] == "timeout"
    assert result["error_json"]["code"] == "PROVIDER_TIMEOUT"


def test_unknown_mcp_tool_is_bad_request():
    hub = McpHub(configs={})
    try:
        result = hub.call("nope", {})
    finally:
        hub.close()
    assert result["ok"] is False
    assert result["code"] == "TOOL_VALIDATION_ERROR"
    assert "unknown MCP tool nope" in result["error"]
    assert result["error_json"]["kind"] == "bad_request"
    assert result["error_json"]["code"] == "MCP_BAD_REQUEST"


def test_start_failure_keeps_the_kind(monkeypatch):
    monkeypatch.setenv("SOCIALCRAWL_API_KEY", "present")
    monkeypatch.setenv("KA_ACCOUNT_MCP", "1")

    async def boom(self):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(_McpServer, "start", boom)
    hub = McpHub(
        configs={"s": {"transport": "stdio", "command": sys.executable}},
        start_timeout=2,
    )
    try:
        result = hub.call("anything", {})
        failed, _until = hub._failures["s"]
        assert isinstance(failed, httpx.ReadTimeout)
        assert classify(failed).name == "timeout"
        assert result["error_json"]["kind"] == "timeout"
        again = hub.call("anything", {})
        assert again["error_json"]["kind"] == "timeout"
    finally:
        hub.close()


def test_stdio_process_that_exits_keeps_a_kind(monkeypatch):
    monkeypatch.setenv("SOCIALCRAWL_API_KEY", "present")
    monkeypatch.setenv("KA_ACCOUNT_MCP", "1")
    hub = McpHub(
        configs={
            "gone": {
                "transport": "stdio",
                "command": sys.executable,
                "args": ["-c", "import sys; sys.exit(0)"],
            },
        },
        start_timeout=5,
    )
    try:
        result = hub.call("missing", {})
        # 进程立刻退出时，SDK 实际抛 mcp.shared.exceptions.MCPError，error.code 是 -32000
        # （CONNECTION_CLOSED），消息是 "Connection closed"。码表把它收成 network。
        assert result["ok"] is False
        failed, _until = hub._failures["gone"]
        assert classify(failed).name == "network"
        assert classify(failed).code == "MCP_NETWORK"
        assert result["error_json"]["kind"] == "network"
        assert result["code"] == "TOOL_UPSTREAM_ERROR"
        assert "Connection closed" in result["error"]
    finally:
        hub.close()


def test_restart_replaces_schemas_instead_of_appending(monkeypatch):
    server = _McpServer("s", {"transport": "stdio", "command": sys.executable})
    tool = SimpleNamespace(name="ping", description="ping", inputSchema={"type": "object", "properties": {}})

    class _Session:
        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(tools=[tool])

    async def boot(self):
        session = _Session()
        session._tool_output_schemas = {}
        self._session = session

    monkeypatch.setattr(_McpServer, "_start_stdio", boot)

    async def twice():
        await server.start()
        await server.reset()
        await server.start()

    asyncio.run(twice())
    assert [item["function"]["name"] for item in server._schemas] == ["ping"]


def test_stdio_start_retries_after_cooldown_and_one_failure_does_not_block_another(monkeypatch, tmp_path):
    import time

    monkeypatch.setenv("SOCIALCRAWL_API_KEY", "present")
    monkeypatch.setenv("KA_ACCOUNT_MCP", "1")
    flag = tmp_path / "up"
    script = tmp_path / "server.py"
    script.write_text(
        "import os, sys\n"
        "flag = sys.argv[1]\n"
        "if not os.path.exists(flag):\n"
        "    open(flag, 'w').close()\n"
        "    raise SystemExit(0)\n"
        "from mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('demo')\n"
        "@server.tool()\n"
        "def ping() -> str:\n"
        "    return 'pong'\n"
        "server.run('stdio')\n",
        encoding="utf-8",
    )
    other = tmp_path / "other.py"
    other.write_text(
        "from mcp.server.mcpserver import MCPServer\n"
        "server = MCPServer('other')\n"
        "@server.tool()\n"
        "def echo() -> str:\n"
        "    return 'ok'\n"
        "server.run('stdio')\n",
        encoding="utf-8",
    )
    hub = McpHub(
        configs={
            "flaky": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(script), str(flag)],
            },
            "steady": {
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(other)],
            },
        },
        start_timeout=8,
    )
    hub._cooldown = 30
    try:
        echo = hub.call("echo", {})
        assert echo["ok"] is True
        assert "ok" in str(echo["data"])
        assert classify(hub._failures["flaky"][0]).name == "network"
        # 冷却内不再启动 flaky。steady 已经在，所以 ping 这时是未知工具，不是再打一次。
        blocked = hub.call("ping", {})
        assert blocked["ok"] is False
        assert "flaky" in hub._failures
        err, _until = hub._failures["flaky"]
        hub._failures["flaky"] = (err, time.monotonic() - 1)
        again = hub.call("ping", {})
        assert again["ok"] is True
        assert "pong" in str(again["data"])
        names = [item["function"]["name"] for item in hub.schemas]
        assert names.count("ping") == 1
        assert names.count("echo") == 1
    finally:
        hub.close()
