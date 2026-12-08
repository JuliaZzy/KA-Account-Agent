"""读取 mcp/servers.json，连接厂商 MCP，并暴露成 OpenAI tools schema。

优先走托管的 Streamable HTTP（SocialCrawl）。Stdio（`npx`）仍支持，但在 Windows 上启动更慢。
原生工具留在 backend.tools；MCP 工具并进同一份 function-calling 列表，模型用 tool_choice=auto 填参数。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from ..config import REPO_ROOT, env
from ..resilience import (
    ClassifiedError,
    classify,
    observe_error,
    redact,
    tool_error_result,
)
from ..services.run_names import ToolErrorCode

_SERVERS_PATH = Path(__file__).resolve().parent / "servers.json"
_START_COOLDOWN_SECONDS = 60.0
log = logging.getLogger(__name__)
_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(value: str) -> str:
    def repl(m: re.Match[str]) -> str:
        return env(m.group(1)) or os.environ.get(m.group(1), "")

    return _ENV_REF.sub(repl, value)


def _expand_env_map(raw: dict[str, Any] | list[Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[str(k)] = _expand(str(v)) if v is not None else env(str(k))
    elif isinstance(raw, list):
        for k in raw:
            name = str(k)
            out[name] = env(name)
    return {k: v for k, v in out.items() if v}


def _expand_headers(raw: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): _expand(str(v)) for k, v in raw.items() if v is not None and _expand(str(v))}


def load_server_configs(path: Path = _SERVERS_PATH) -> dict[str, dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    servers = data.get("mcpServers") or {}
    if not isinstance(servers, dict):
        return {}
    return {str(k): v for k, v in servers.items() if isinstance(v, dict)}


def _input_schema(tool: Any) -> dict[str, Any]:
    """MCP SDK 把线上的 inputSchema 收成 input_schema。只读旧名字会拿到 None，参数表变成空对象。"""
    for name in ("input_schema", "inputSchema"):
        raw = getattr(tool, name, None)
        if isinstance(raw, dict) and raw:
            return raw
    return {"type": "object", "properties": {}}


def mcp_tool_to_openai_schema(tool: Any, *, prefix: str = "") -> dict[str, Any]:
    name = str(tool.name)
    if prefix and not name.startswith(prefix):
        name = f"{prefix}{name}"
    params = _input_schema(tool)
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": (tool.description or name).strip(),
            "parameters": params,
        },
    }


def _tool_code(err: BaseException) -> str:
    """工具结果的 code 仍是 ToolErrorCode。bad_request 才算参数校验，其余算上游。"""
    if classify(err).name == "bad_request":
        return str(ToolErrorCode.VALIDATION)
    return str(ToolErrorCode.UPSTREAM)


def _translate_mcp(err: BaseException, *, server: str) -> BaseException:
    """仅标记 MCP 来源，原始 RPC / HTTP / 本地异常交给统一识别表。"""
    return observe_error(err, boundary="mcp", provider=f"mcp:{server}", operation="mcp.call")


def mcp_call_result(text: str, *, is_error: bool) -> dict[str, Any]:
    """把一条 MCP 工具结果收成和原生工具一样的 `{ok, data, error, code}`。

    JSON-RPC 失败有时只是普通文本，`isError` 仍是 false。记成 `ok: false` 后，子调用算失败，
    运行列表用和其他工具一样的告警。文本匹配只是这条路径的兜底；带 error.code 的异常走 `_translate_mcp`。
    """
    # 成功结果不截到 500：工具正文要比错误出口长。密钥仍先脱敏。
    body = redact((text or "").strip())
    if is_error or body.lower().startswith("mcp error"):
        validation = "32602" in body or "invalid arguments" in body.lower() or "validation" in body.lower()
        kind = "bad_request" if validation else "tool_error"
        err = ClassifiedError(kind, body or "MCP tool failed", code=f"MCP_{kind.upper()}")
        code = ToolErrorCode.VALIDATION if validation else ToolErrorCode.UPSTREAM
        return tool_error_result(err, code=str(code))
    try:
        data: Any = json.loads(body) if body else {}
    except json.JSONDecodeError:
        data = {"text": body}
    return {"ok": True, "data": data, "error": None}


def _content_to_text(result: Any) -> str:
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(str(text))
        else:
            parts.append(str(block))
    if not parts and getattr(result, "structuredContent", None) is not None:
        return json.dumps(result.structuredContent, ensure_ascii=False)
    return "\n".join(parts) if parts else json.dumps({"ok": True}, ensure_ascii=False)


def mcp_enabled() -> bool:
    """只有配了 key 才连 SocialCrawl。

    pytest 里除非 KA_ACCOUNT_MCP=1，否则跳过。不然每次空计划都会在 CI 里开一次网络会话。
    """
    if not env("SOCIALCRAWL_API_KEY"):
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return env("KA_ACCOUNT_MCP") == "1"
    return True


class _McpServer:
    """一条 MCP 连接（HTTP 或 stdio）和它列出的工具。"""

    def __init__(self, name: str, cfg: dict[str, Any]):
        self.name = name
        self.cfg = cfg
        self._transport_cm: Any = None
        self._session_cm: Any = None
        self._http: httpx.AsyncClient | None = None
        self._session: ClientSession | None = None
        self._schemas: list[dict[str, Any]] = []
        self._tool_names: set[str] = set()

    async def start(self) -> None:
        if self._session is not None:
            return
        transport = str(self.cfg.get("transport") or "stdio").lower()
        if transport in ("http", "streamable_http", "sse"):
            await self._start_http()
        else:
            await self._start_stdio()
        assert self._session is not None
        try:
            await self._session.initialize()
            listed = await self._session.list_tools()
        except Exception:
            await self.reset()
            raise
        # 客户端会按 outputSchema 校验 structuredContent。SocialCrawl 经常多返回字段（例如 warnings）。
        # 保留缓存键、清掉 schema，这样 validate_tool_result 变成空操作，也不用重新 list_tools。
        cached = getattr(self._session, "_tool_output_schemas", None)
        if isinstance(cached, dict):
            for key in list(cached):
                cached[key] = None
        # 重连时整表替换。追加会把上一轮的 schema 再抄一遍。
        schemas: list[dict[str, Any]] = []
        names: set[str] = set()
        for tool in listed.tools:
            schema = mcp_tool_to_openai_schema(tool)
            schemas.append(schema)
            names.add(schema["function"]["name"])
        self._schemas = schemas
        self._tool_names = names

    async def _start_http(self) -> None:
        url = _expand(str(self.cfg.get("url") or ""))
        if not url:
            raise ClassifiedError("config", f"MCP server {self.name!r} has no url", code="CONFIG")
        headers = _expand_headers(self.cfg.get("headers"))
        self._http = httpx.AsyncClient(headers=headers, timeout=60.0)
        self._transport_cm = streamable_http_client(url, http_client=self._http)
        streams = await self._transport_cm.__aenter__()
        # TransportStreams 是类似元组的 (read, write, …)
        read, write = streams[0], streams[1]
        self._session_cm = ClientSession(read, write)
        self._session = await self._session_cm.__aenter__()

    async def _start_stdio(self) -> None:
        command = _expand(str(self.cfg.get("command") or ""))
        args = [_expand(str(a)) for a in (self.cfg.get("args") or [])]
        if not command:
            raise ClassifiedError("config", f"MCP server {self.name!r} has no command", code="CONFIG")
        params = StdioServerParameters(
            command=command,
            args=args,
            env={**os.environ, **_expand_env_map(self.cfg.get("env"))} or None,
            cwd=str(REPO_ROOT),
        )
        self._transport_cm = stdio_client(params)
        read, write = await self._transport_cm.__aenter__()
        self._session_cm = ClientSession(read, write)
        self._session = await self._session_cm.__aenter__()

    async def call(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        await self.start()
        assert self._session is not None
        try:
            result = await self._session.call_tool(tool_name, arguments or {})
            return mcp_call_result(_content_to_text(result), is_error=bool(getattr(result, "isError", False)))
        except Exception as err:
            translated = _translate_mcp(err, server=self.name) or err
            # 这次失败不自动再打。断连或超时把会话清掉，下一次调用再连。目录里的工具名留着。
            if classify(translated).name in ("network", "timeout"):
                await self.reset()
            return tool_error_result(translated, code=_tool_code(translated))

    async def reset(self) -> None:
        """丢掉会话和传输，留下工具目录。

        anyio 的 cancel scope 要在进入它的同一个任务里退出。每次调用是单独提交的任务，
        `__aexit__` 可能因此失败。失败也要把引用置空，否则下一次 start 会以为还连着。
        """
        if self._session_cm is not None:
            with contextlib.suppress(Exception):
                await self._session_cm.__aexit__(None, None, None)
            self._session_cm = None
            self._session = None
        if self._transport_cm is not None:
            with contextlib.suppress(Exception):
                await self._transport_cm.__aexit__(None, None, None)
            self._transport_cm = None
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.aclose()
            self._http = None

    async def close(self) -> None:
        await self.reset()
        self._schemas.clear()
        self._tool_names.clear()


class McpHub:
    """进程级 MCP 工具表。第一次用到时才连接。

    MCP 会话绑在一个事件循环上，所以用守护线程留一个长生命周期的循环，再把工作投递过去。
    每次调用都 asyncio.run 的话，list_tools 之后连接就关了。
    """

    def __init__(self, configs: dict[str, dict[str, Any]] | None = None, *, start_timeout: float = 30.0):
        self._configs = configs if configs is not None else load_server_configs()
        self._servers: dict[str, _McpServer] = {}
        self._by_tool: dict[str, _McpServer] = {}
        self._ready = False
        self._failures: dict[str, tuple[BaseException, float]] = {}
        self._cooldown = _START_COOLDOWN_SECONDS
        self._start_timeout = start_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        # 这个进程只有一个循环。两个调用方不能各起一个线程。
        self._loop_lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """返回专用循环。调用方用 `run_coroutine_threadsafe` 提交。"""
        with self._loop_lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            loop = asyncio.new_event_loop()
            ready = threading.Event()

            def _run_loop() -> None:
                asyncio.set_event_loop(loop)
                ready.set()
                loop.run_forever()

            thread = threading.Thread(target=_run_loop, name="ka_account-mcp", daemon=True)
            thread.start()
            if not ready.wait(timeout=5):
                loop.call_soon_threadsafe(loop.stop)
                thread.join(timeout=1)
                raise RuntimeError("MCP event loop did not start")
            self._loop = loop
            self._thread = thread
            return loop

    def _run(self, coro: Any, *, timeout: float | None = None) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout=timeout if timeout is not None else max(60.0, self._start_timeout + 30))
        except (TimeoutError, concurrent.futures.TimeoutError) as err:
            fut.cancel()
            observe_error(err, boundary="mcp", operation="mcp.wait")
            raise

    def _configured(self, cfg: dict[str, Any]) -> bool:
        transport = str(cfg.get("transport") or "stdio").lower()
        if transport in ("http", "streamable_http", "sse"):
            return bool(cfg.get("url"))
        return bool(cfg.get("command"))

    def _due(self, now: float | None = None) -> list[str]:
        """还没连上、并且冷却已过的 server。已有会话的不再启动。"""
        now = time.monotonic() if now is None else now
        due: list[str] = []
        for name, cfg in self._configs.items():
            if not self._configured(cfg):
                continue
            server = self._servers.get(name)
            if server is not None and server._session is not None:
                continue
            failed = self._failures.get(name)
            if failed is not None and now < failed[1]:
                continue
            due.append(name)
        return due

    async def _ensure_async(self) -> None:
        if not mcp_enabled():
            self._ready = True
            return
        for name in self._due():
            cfg = self._configs[name]
            server = self._servers.get(name) or _McpServer(name, cfg)
            try:
                await asyncio.wait_for(server.start(), timeout=self._start_timeout)
            except Exception as err:
                failed = _translate_mcp(err, server=name)
                self._failures[name] = (failed, time.monotonic() + self._cooldown)
                with contextlib.suppress(Exception):
                    await server.reset()
                log.warning("MCP %s failed to start: %s", name, failed)
                continue
            self._failures.pop(name, None)
            self._servers[name] = server
            for tool_name in server._tool_names:
                self._by_tool[tool_name] = server
        self._ready = True

    def ensure(self) -> None:
        if not mcp_enabled():
            if not self._ready:
                self._run(self._ensure_async(), timeout=self._start_timeout + 15)
            return
        if self._due():
            self._run(self._ensure_async(), timeout=self._start_timeout + 15)

    @property
    def schemas(self) -> list[dict[str, Any]]:
        try:
            self.ensure()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for server in self._servers.values():
            out.extend(server._schemas)
        return out

    def has_tool(self, name: str) -> bool:
        try:
            self.ensure()
        except Exception:
            return False
        return name in self._by_tool

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            self.ensure()
        except Exception as err:
            return tool_error_result(err, code=_tool_code(err))
        server = self._by_tool.get(name)
        if server is None:
            # 唯一的 server 还在冷却里时，调用方看到的是启动失败，不是「没有这个工具」。
            if not self._by_tool and self._failures:
                err = next(iter(self._failures.values()))[0]
                return tool_error_result(err, code=_tool_code(err))
            missing = ClassifiedError("bad_request", f"unknown MCP tool {name}", code="MCP_BAD_REQUEST")
            return tool_error_result(missing, code=str(ToolErrorCode.VALIDATION))
        try:
            return self._run(server.call(name, arguments))
        except Exception as err:
            return tool_error_result(err, code=_tool_code(err))

    def close(self) -> None:
        async def _close_all() -> None:
            for server in list(self._servers.values()):
                with contextlib.suppress(Exception):
                    await server.close()
            self._servers.clear()
            self._by_tool.clear()
            self._ready = False
            self._failures.clear()

        with self._loop_lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is not None and loop.is_running():
            with contextlib.suppress(Exception):
                fut = asyncio.run_coroutine_threadsafe(_close_all(), loop)
                fut.result(timeout=15)
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None:
                thread.join(timeout=5)


_hub: McpHub | None = None


def get_hub() -> McpHub:
    global _hub
    if _hub is None:
        _hub = McpHub()
    return _hub


def reset_hub() -> None:
    global _hub
    if _hub is not None:
        _hub.close()
        _hub = None


def make_mcp_tool_fn(hub: McpHub, tool_name: str) -> Callable[..., dict[str, Any]]:
    def run(arguments: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        return hub.call(tool_name, arguments if isinstance(arguments, dict) else {})

    return run
