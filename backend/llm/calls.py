"""模型选择和调用的统一入口，已有事件循环的调用方直接 await call_model_async。

Qwen 负责回答、标题和翻译等短文本，DeepSeek 关闭思考后负责结构化输出、工具和报告。
未传测试替身时按品牌打开厂商客户端，不设置 max_tokens；OCR 留在 documents。
正常返回但缺失 usage 时使用 estimated；调用被取消时无法确认完整用量，记录 unknown，
并将模型账本、步骤和结束事件一起收口，不把取消计入供应商熔断。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import inspect
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from types import SimpleNamespace
from typing import Any, Literal

from ..resilience import (
    KIND_CAPACITY,
    KIND_INVALID_JSON,
    KIND_PROVIDER,
    ClassifiedError,
    ModelCapacityExceeded,
    ProviderError,
    breaker,
    classify,
    fallback_group,
    kind_policy,
    observe_error,
    safe_text,
    to_error_json,
)
from ..resilience.decision import RecoveryContext, decide
from ..run_policy import RunStopped
from ..services.entry_guard import acquire_model, org_budget
from ..services.run_execution import check_run_control
from ..services.run_names import EntryErrorCode, StepEvent, StepStatus
from .client import VENDORS, client_for
from .json_check import repair_json_async
from .parse import parse_model_json, take_json_tolerance
from .routing import (
    ROUTING_POLICY_VERSION,
    RouteDecision,
    RouteReason,
    policy_for,
    quality_check,
    route_payload,
)
from .types import AssistantTurn, ToolCall

log = logging.getLogger(__name__)

DEEPSEEK_FLASH = "deepseek-flash"
QWEN_PLAN = "qwen3.7-flash"

Kind = Literal["chat_completion", "response"]
Expect = Literal["json", "text", "tools"]
Brand = Literal["deepseek", "qwen", "fake"]
# Official OpenAI-compatible APIs reject dots. Internal names keep them (`po.draft`).
_VENDOR_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]+$")


class ModelBudgetExceeded(ClassifiedError):
    """额度顶住了这次厂商调用。

    `scope` 是 `route`（这一用途自己的顶）、`run`（这条 run 的安全网）或 `org`（经销商日额度）。
    收尾那句回答不受这些顶限制。模型行上的码是 `COST_BUDGET_EXCEEDED`，Run 上仍是 `QUOTA_EXCEEDED`。
    """

    kind = "budget"
    code = EntryErrorCode.COST_BUDGET_EXCEEDED
    run_code = "QUOTA_EXCEEDED"
    boundary = "budget"

    def __init__(self, scope: str = "run") -> None:
        super().__init__(message=str(EntryErrorCode.COST_BUDGET_EXCEEDED))
        self.scope = scope if scope in ("route", "run", "org") else "run"


class ModelOutputError(ClassifiedError, ValueError):
    """模型回了话，但正文不是能用的 JSON 对象。

    `raw` 是它写下的原文，围栏也留着，调用方可以拿回去要求改正。
    """

    kind = "invalid_json"
    boundary = "model_output"

    def __init__(self, message: str, *, raw: str = "", finish_reason: str | None = None) -> None:
        super().__init__(message=message)
        self.raw = raw
        self.finish_reason = finish_reason


class JsonRepairExhausted(ModelOutputError):
    """JSON 修复次数用完了，对象还是不能用。

    子任务把它收成失败结果交给 answer。没有上层接住时，Worker 按 `invalid_json` 扣次数重试，最多 3 次，用尽再写死信。
    `message` 是交给用户的那句。
    """

    def __init__(
        self, message: str, *, raw: str = "", finish_reason: str | None = None,
        code: str = "JSON_REPAIR_EXHAUSTED",
    ) -> None:
        super().__init__(message, raw=raw, finish_reason=finish_reason)
        self.code = code


_FINISH: contextvars.ContextVar[str | None] = contextvars.ContextVar("model_finish_reason", default=None)


def last_finish_reason() -> str | None:
    """Why the vendor stopped the call that just returned or just failed to parse."""
    return _FINISH.get()


@dataclass
class ModelResult:
    brand: str
    model: str
    body: Any
    prompt_tokens: int
    completion_tokens: int
    usage_source: str
    error: str | None = None
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    cache_creation_tokens: int | None = None
    reasoning: str | None = None
    finish_reason: str | None = None
    budget_scope: str | None = None


@dataclass
class _Transport:
    response: Any
    client: Any
    tool_alias: dict[str, str] = field(default_factory=dict)


@dataclass
class _Ledger:
    db: Any
    run_id: str
    step_id: str | None
    org_id: str
    trace_id: str | None
    purpose: str | None
    call_id: str | None = None
    activity_key: str | None = None


def _estimate_tokens(text: str) -> int:
    """Stand-in count when the vendor omits usage. A CJK character is about one token."""
    cjk = other = 0
    for ch in text or "":
        if "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf" or "\u3040" <= ch <= "\u30ff":
            cjk += 1
        else:
            other += 1
    return cjk + other // 4


def _prompt_text(system: str, messages: list[dict[str, Any]]) -> str:
    parts = [system]
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
    return "\n".join(parts)


def _ledger_brand(brand: Brand, client: Any) -> Brand:
    """FakeLLM is always recorded as brand fake, regardless of the wrapper's vendor."""
    from .fake import FakeLLM

    if isinstance(client, FakeLLM):
        return "fake"
    return brand


def _vendor_usage(client: Any) -> dict[str, int | None] | None:
    """返回模型实际使用的 token 数量，没有就返回 None"""
    usage = getattr(client, "last_usage", None)
    if not isinstance(usage, dict):
        return None
    if "prompt_tokens" not in usage and "completion_tokens" not in usage:
        return None
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    if prompt == 0 and completion == 0:
        return None
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": _optional_usage_int(usage.get("cache_hit_tokens")),
        "cache_miss_tokens": _optional_usage_int(usage.get("cache_miss_tokens")),
        "cache_creation_tokens": _optional_usage_int(usage.get("cache_creation_tokens")),
    }


def _optional_usage_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return None


def _tokens(
    client: Any, system: str, messages: list[dict[str, Any]], completion: str,
) -> tuple[int, int, str, dict[str, int | None]]:
    taken = _vendor_usage(client)
    if taken is not None:
        cache = {key: taken[key] for key in (
            "cache_hit_tokens", "cache_miss_tokens", "cache_creation_tokens",
        )}
        return int(taken["prompt_tokens"] or 0), int(taken["completion_tokens"] or 0), "actual", cache
    return (
        _estimate_tokens(_prompt_text(system, messages)), _estimate_tokens(completion), "estimated",
        {"cache_hit_tokens": None, "cache_miss_tokens": None, "cache_creation_tokens": None},
    )


def _finish_reason(raw: Any) -> str | None:
    """Vendor stop reason. `length` means the output hit the model's token cap."""
    try:
        choice = raw["choices"][0] if isinstance(raw, dict) else raw.choices[0]
    except (AttributeError, IndexError, KeyError, TypeError):
        return None
    reason = choice.get("finish_reason") if isinstance(choice, dict) else getattr(choice, "finish_reason", None)
    return str(reason) if reason else None


def _note_truncation(ledger: Any, purpose: str | None) -> None:
    if ledger is None:
        return
    _note(ledger, StepEvent.MODEL_OUTPUT_TRUNCATED, {"purpose": purpose, "finish_reason": "length"})


def _bad_response(message: str) -> ClassifiedError:
    """200 里没有可用的 message。这是厂商返回坏了，不是 JSON 写坏。"""
    return ClassifiedError("bad_response", message, code="PROVIDER_BAD_RESPONSE")


def _message_text(resp: Any) -> str:
    try:
        if isinstance(resp, dict):
            return str(resp["choices"][0]["message"]["content"] or "")
        return str(resp.choices[0].message.content or "")
    except (KeyError, IndexError, TypeError, AttributeError) as err:
        raise _bad_response("model did not return a message") from err


def _flash_input(messages: list[dict[str, Any]]) -> str | list[dict[str, Any]]:
    if len(messages) == 1 and isinstance(messages[0].get("content"), str):
        return messages[0]["content"]
    return messages


def _tool_arguments(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_format(schema: dict[str, Any] | None) -> dict[str, Any]:
    if schema:
        return {"format": {"type": "json_schema", "name": schema["name"], "schema": schema["schema"]}}
    return {"format": {"type": "json_object"}}


# 并发名额跟这一次任务的事件循环走。
# 不要做成全进程共用：上一次 asyncio.run 结束时循环已经关掉，旧名额还绑在那个循环上，下一次任务用不了。
_vendor_limits: contextvars.ContextVar[dict[str, asyncio.Semaphore] | None] = contextvars.ContextVar(
    "vendor_limits", default=None,
)
_tool_slots: contextvars.ContextVar[asyncio.Semaphore | None] = contextvars.ContextVar(
    "tool_slots", default=None,
)


def _vendor_limit(brand: str) -> asyncio.Semaphore:
    """限制这一次任务里，同时打给同一家模型的次数。"""
    limits = _vendor_limits.get()
    if limits is None:
        limits = {}
        _vendor_limits.set(limits)
    sem = limits.get(brand)
    if sem is None:
        sem = asyncio.Semaphore(8)
        limits[brand] = sem
    return sem


def tool_limit() -> asyncio.Semaphore:
    """限制这一次任务里，同时跑的阻塞操作：查库、表格处理、代码沙箱。"""
    sem = _tool_slots.get()
    if sem is None:
        sem = asyncio.Semaphore(4)
        _tool_slots.set(sem)
    return sem


async def _wait(value: Any) -> Any:
    """是协程就等它跑完；是普通返回值就原样交回去。

    测试还会把 `_invoke` 和 `_call_model_once` 换成普通函数。
    对普通函数直接等待会报错，所以先看一眼再决定等不等。
    """
    if inspect.isawaitable(value):
        return await value
    return value


async def _call_deepseek(
    client: Any, *, kind: Kind, model: str, system: str, messages: list[dict[str, Any]],
    stream: bool, temperature: float | None, top_p: float | None,
    schema: dict[str, Any] | None, tools: list[dict[str, Any]] | None,
    tool_choice: str | None, reasoning_effort: str | None,
    on_text: Callable[..., None] | None = None,
) -> Any:
    def _sync_invoke() -> Any:
        if kind == "response":
            return client.response(
                model=model, instructions=system, input=_flash_input(messages),
                text=_json_format(schema), reasoning_effort=reasoning_effort,
                temperature=temperature, **({} if top_p is None else {"top_p": top_p}),
            )
        kwargs: dict[str, Any] = {"model": model, "messages": [{"role": "system", "content": system}, *messages]}
        if temperature is not None:
            kwargs["temperature"] = temperature
        if top_p is not None:
            kwargs["top_p"] = top_p
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = tool_choice or "auto"
        elif schema is not None:
            # 聊天补全只认 json_object。提示里已经有 json 示例；这里挡住正文后面的说明。
            kwargs["response_format"] = {"type": "json_object"}
        if reasoning_effort:
            kwargs["reasoning_effort"] = reasoning_effort
        if stream:
            kwargs["stream"] = True
            kwargs["stream_options"] = {"include_usage": True}
        return client.chat_completion(**kwargs)

    async def _consume(resp: Any) -> Any:
        assembler = _StreamAssembler(on_text) if on_text is not None else None
        chunks: list[Any] = []
        source = (
            _with_idle_timeout(resp, deepseek_chunk_idle_seconds())
            if _is_async_stream(resp)
            else _with_sync_idle_timeout(resp, deepseek_chunk_idle_seconds())
        )
        async for item in source:
            if assembler is not None:
                assembler.feed(item)
            else:
                chunks.append(item)
        return _Assembled(assembler.result()) if assembler is not None else chunks

    async def _run() -> Any:
        # DeepSeek 的调用库是同步的。它卡在事件循环里时，超时等不到它结束，
        # 所以真正发请求放到别的线程，循环才能继续干别的事。
        resp = await asyncio.to_thread(_sync_invoke)
        if inspect.isawaitable(resp):
            resp = await resp
        if stream and (_is_async_stream(resp) or _is_sync_stream(resp)):
            return await _consume(resp)
        return resp

    # 供应商自己的超时也是 30 秒。这里再包一层，测试可以改这个上限。
    # 请求返回之后，回答还在一段一段往外吐的时间也算在里面。
    async with _vendor_limit("deepseek"):
        return await asyncio.wait_for(_run(), timeout=deepseek_total_timeout_seconds())


def _qwen_schema(schema: dict[str, Any] | None) -> dict[str, Any] | None:
    if not schema:
        return None
    # strict json_schema 校验失败时，调用方改要 json_object，再由代码对字段。
    if schema.get("type") == "json_object":
        return {"type": "json_object"}
    body = schema.get("schema") if isinstance(schema.get("schema"), dict) else schema
    return {
        "type": "json_schema",
        "json_schema": {
            "name": str(schema.get("name") or "response"),
            "strict": bool(schema.get("strict", True)),
            "schema": body,
        },
    }


_call_timeout_cap: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "ka_call_timeout_cap", default=None,
)


@contextlib.contextmanager
def bound_call_timeout(seconds: float):
    """这次调用的厂商超时不超过 seconds。折叠用它把单次调用限制在剩余截止时间内。"""
    token = _call_timeout_cap.set(seconds)
    try:
        yield
    finally:
        _call_timeout_cap.reset(token)


def _capped_timeout(default: float) -> float:
    cap = _call_timeout_cap.get()
    if cap is None:
        return default
    return min(default, max(cap, 0.01))


def qwen_total_timeout_seconds() -> float:
    """Ceiling for one Qwen call, first byte to last chunk. Normal calls take 2-6s."""
    return _capped_timeout(_env_seconds("KA_ACCOUNT_QWEN_TIMEOUT_SECONDS", 30.0))


def qwen_chunk_idle_seconds() -> float:
    """Longest silence tolerated between two stream chunks once the stream has started."""
    return _env_seconds("KA_ACCOUNT_QWEN_CHUNK_IDLE_SECONDS", 10.0)


def deepseek_total_timeout_seconds() -> float:
    """Ceiling for one DeepSeek call. B1 saw a 30.2s extract with the SDK at 7200s."""
    return _capped_timeout(_env_seconds("KA_ACCOUNT_DEEPSEEK_TIMEOUT_SECONDS", 30.0))


def deepseek_chunk_idle_seconds() -> float:
    """Longest silence tolerated between two stream chunks once the stream has started."""
    return _env_seconds("KA_ACCOUNT_DEEPSEEK_CHUNK_IDLE_SECONDS", 10.0)


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


_STREAM_END = object()


async def _with_idle_timeout(stream: Any, idle_seconds: float) -> Any:
    """Yield stream items, raising TimeoutError when the next one takes too long."""
    iterator = stream.__aiter__()
    try:
        while True:
            try:
                item = await asyncio.wait_for(iterator.__anext__(), timeout=idle_seconds)
            except StopAsyncIteration:
                return
            yield item
    finally:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            # Best effort: the error that ended the stream matters more than a failed close.
            with contextlib.suppress(Exception):
                await close()


async def _with_sync_idle_timeout(stream: Any, idle_seconds: float) -> Any:
    """Yield sync stream items, raising TimeoutError when the next one takes too long."""
    iterator = iter(stream)
    try:
        while True:
            item = await asyncio.wait_for(
                asyncio.to_thread(next, iterator, _STREAM_END),
                timeout=idle_seconds,
            )
            if item is _STREAM_END:
                return
            yield item
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()


def _is_async_stream(resp: Any) -> bool:
    return inspect.isasyncgen(resp) or (
        hasattr(resp, "__aiter__") and not hasattr(resp, "__iter__")
    )


def _is_sync_stream(resp: Any) -> bool:
    if isinstance(resp, (dict, str, bytes, list, tuple)):
        return False
    return hasattr(resp, "__iter__") and not hasattr(resp, "choices")


async def _call_qwen(
    client: Any, *, kind: Kind, model: str, system: str, messages: list[dict[str, Any]],
    stream: bool, temperature: float | None, tools: list[dict[str, Any]] | None,
    tool_choice: str | None, reasoning_effort: str | None,
    schema: dict[str, Any] | None = None,
    on_text: Callable[..., None] | None = None,
) -> Any:
    thinking = None
    if reasoning_effort == "none":
        thinking = {"enable_thinking": False}
    elif reasoning_effort:
        thinking = {"enable_thinking": True}

    async def _run() -> Any:
        if kind == "response":
            resp = client.response(
                model=model, input=[{"role": "system", "content": system}, *messages],
                stream=stream, tools=tools, tool_choice=tool_choice,
                reasoning_effort=reasoning_effort, extra_body=thinking,
            )
        else:
            kwargs: dict[str, Any] = {
                "model": model, "messages": [{"role": "system", "content": system}, *messages],
            }
            if stream:
                kwargs["stream"] = True
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = tool_choice or "auto"
            fmt = _qwen_schema(schema)
            if fmt is not None:
                kwargs["response_format"] = fmt
            if thinking:
                kwargs["extra_body"] = thinking
            resp = client.chat_completion(**kwargs)
        # Real QwenClient methods are async; sync test doubles return the body directly.
        if inspect.isawaitable(resp):
            resp = await resp
        # The stream must be consumed on the loop that created it: a later asyncio.run
        # would close that loop and make the generator unusable. Chunks are fed to the
        # assembler as they arrive so `on_text` (live reply_updated) fires during the
        # stream, not after it ends.
        if stream and (
            inspect.isasyncgen(resp)
            or (hasattr(resp, "__aiter__") and not hasattr(resp, "__iter__"))
        ):
            assembler = _StreamAssembler(on_text) if on_text is not None else None
            chunks: list[Any] = []
            async for item in _with_idle_timeout(resp, qwen_chunk_idle_seconds()):
                if assembler is not None:
                    assembler.feed(item)
                else:
                    chunks.append(item)
            return _Assembled(assembler.result()) if assembler is not None else chunks
        return resp

    del temperature
    # The SDK client's own timeout is 7200s, so without this a stalled call can run for
    # over a minute (A3 saw 71s) before the fallback model gets a chance. TimeoutError
    # is classified as a retryable `timeout` ProviderError, which routing falls back on.
    async with _vendor_limit("qwen"):
        return await asyncio.wait_for(_run(), timeout=qwen_total_timeout_seconds())


async def _call_double(
    client: Any, *, kind: Kind, model: str, system: str, messages: list[dict[str, Any]],
    stream: bool, temperature: float | None, top_p: float | None,
    schema: dict[str, Any] | None, tools: list[dict[str, Any]] | None,
    tool_choice: str | None, reasoning_effort: str | None,
) -> Any:
    """FakeLLM and the other test doubles. They are not one of the four clients."""
    # 区分 chat completion & response 的传参
    if kind == "response":
        response = getattr(client, "response", None)
        if response is None:
            raise TypeError(f"{type(client).__name__} cannot answer a Responses call")
        result = response(
            model=model, instructions=system, input=_flash_input(messages),
            text=_json_format(schema), reasoning_effort=reasoning_effort,
            temperature=temperature, **({} if top_p is None else {"top_p": top_p}),
        )
        if inspect.isawaitable(result):
            result = await result
        return result
    chat = getattr(client, "chat_completion", None)
    if chat is None:
        raise TypeError(f"{type(client).__name__} cannot answer a run")

    # 其他形式传参
    kwargs: dict[str, Any] = {
        "model": model, "messages": [{"role": "system", "content": system}, *messages],
    }
    extras = {
        "temperature": temperature, "top_p": top_p, "tools": tools,
        "tool_choice": (tool_choice or "auto") if tools else None,
        "reasoning_effort": reasoning_effort, "stream": True if stream else None,
    }
    params = inspect.signature(chat).parameters
    accept_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    for key, value in extras.items():
        if value is None:
            continue
        if accept_any or key in params:
            kwargs[key] = value
    result = chat(**kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result


class _Assembled:
    """A stream already folded into one response while its event loop was still open."""

    def __init__(self, response: Any) -> None:
        self.response = response


class _StreamAssembler:
    """Folds chat-completion chunks into one message and reports text as it grows."""

    def __init__(self, on_text: Callable[..., None]) -> None:
        self._on_text = on_text
        self._parts: list[str] = []
        self._reasoning: list[str] = []
        self._calls: dict[int, dict[str, str]] = {}

    def feed(self, chunk: Any) -> None:
        delta = _choice_delta(chunk)
        piece = _delta_text(delta)
        thought = _delta_reasoning(delta)
        if thought:
            self._reasoning.append(thought)
        if piece:
            self._parts.append(piece)
        if piece or thought:
            self._on_text("".join(self._parts), reasoning="".join(self._reasoning))
        _take_tool_delta(self._calls, delta)

    def result(self) -> Any:
        message = SimpleNamespace(
            content="".join(self._parts) or None,
            reasoning_content="".join(self._reasoning) or None,
            tool_calls=[_tool_namespace(self._calls[index]) for index in sorted(self._calls)] or None,
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


async def _assemble_stream(chunks: Any, on_text: Callable[..., None]) -> Any:
    """Fold a sync or async chunk stream on the caller's loop."""
    assembler = _StreamAssembler(on_text)
    if _is_async_stream(chunks):
        async for chunk in chunks:
            assembler.feed(chunk)
    else:
        for chunk in chunks:
            assembler.feed(chunk)
    return assembler.result()


def _choice_delta(chunk: Any) -> Any:
    if isinstance(chunk, dict):
        choices = chunk.get("choices") or []
        if not choices:
            return None
        return (choices[0] or {}).get("delta")
    choices = getattr(chunk, "choices", None) or []
    if not choices:
        return None
    return getattr(choices[0], "delta", None)


def _delta_text(delta: Any) -> str:
    if delta is None:
        return ""
    content = delta.get("content") if isinstance(delta, dict) else getattr(delta, "content", None)
    return content if isinstance(content, str) else ""


def _delta_reasoning(delta: Any) -> str:
    if delta is None:
        return ""
    content = (
        delta.get("reasoning_content")
        if isinstance(delta, dict)
        else getattr(delta, "reasoning_content", None)
    )
    return content if isinstance(content, str) else ""


def _extract_reasoning(raw: Any) -> str | None:
    if isinstance(raw, AssistantTurn):
        value = getattr(raw, "reasoning_content", None)
        return value.strip() if isinstance(value, str) and value.strip() else None
    message: Any = None
    if isinstance(raw, dict):
        choices = raw.get("choices") or []
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
    else:
        choices = getattr(raw, "choices", None) or []
        if choices:
            message = getattr(choices[0], "message", None)
    value = (
        message.get("reasoning_content")
        if isinstance(message, dict)
        else getattr(message, "reasoning_content", None)
    )
    return value.strip() if isinstance(value, str) and value.strip() else None


def _take_tool_delta(calls: dict[int, dict[str, str]], delta: Any) -> None:
    if delta is None:
        return
    raw = delta.get("tool_calls") if isinstance(delta, dict) else getattr(delta, "tool_calls", None)
    for call in raw or []:
        if isinstance(call, dict):
            index = int(call.get("index") or 0)
            slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if call.get("id"):
                slot["id"] = str(call["id"])
            function = call.get("function") or {}
            if function.get("name"):
                slot["name"] = str(function["name"])
            if function.get("arguments"):
                slot["arguments"] += str(function["arguments"])
            continue
        index = int(getattr(call, "index", 0) or 0)
        slot = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
        if getattr(call, "id", None):
            slot["id"] = str(call.id)
        function = getattr(call, "function", None)
        name = getattr(function, "name", None) if function is not None else None
        arguments = getattr(function, "arguments", None) if function is not None else None
        if name:
            slot["name"] = str(name)
        if arguments:
            slot["arguments"] += str(arguments)


def _safe_tool_name(name: str) -> str | None:
    safe = name.replace(".", "_")
    return safe if _VENDOR_TOOL_NAME.fullmatch(safe) else None


def _tools_for_vendor(tools: list[dict[str, Any]] | None) -> tuple[list[dict[str, Any]] | None, dict[str, str]]:
    """Post names the vendor accepts. The alias maps posted name → internal name."""
    if not tools:
        return tools, {}
    alias: dict[str, str] = {}
    out: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        func = tool.get("function")
        if not isinstance(func, dict):
            out.append(tool)
            continue
        name = func.get("name")
        if not isinstance(name, str):
            continue
        safe = _safe_tool_name(name)
        if safe is None:
            continue
        if safe != name:
            alias[safe] = name
        out.append({**tool, "function": {**func, "name": safe}})
    return out, alias


def _messages_for_vendor(messages: list[dict[str, Any]], alias: dict[str, str]) -> list[dict[str, Any]]:
    posted = {original: safe for safe, original in alias.items()}
    rewritten: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict) or not msg.get("tool_calls"):
            rewritten.append(msg)
            continue
        calls = []
        for call in msg["tool_calls"]:
            if not isinstance(call, dict):
                calls.append(call)
                continue
            func = dict(call.get("function") or {})
            name = func.get("name")
            if isinstance(name, str):
                safe = posted.get(name) or _safe_tool_name(name)
                if safe:
                    func = {**func, "name": safe}
                    if safe != name:
                        alias.setdefault(safe, name)
            calls.append({**call, "function": func})
        rewritten.append({**msg, "tool_calls": calls})
    return rewritten


def _restore_tool_name(name: str, alias: dict[str, str]) -> str:
    return alias.get(name, name)


def _tool_namespace(slot: dict[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        id=slot["id"],
        function=SimpleNamespace(name=slot["name"], arguments=slot["arguments"]),
    )


async def _invoke(
    *,
    brand: str,
    model_name: str,
    kind: Kind,
    expect: Expect,
    temperature: float | None,
    top_p: float | None,
    system: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None,
    tool_choice: str | None,
    reasoning_effort: str | None,
    client: Any,
    on_text: Callable[[str], None] | None = None,
) -> _Transport:
    """One vendor call. Tests replace this; the ledger in `call_model_async` still runs."""
    stream = on_text is not None and kind == "chat_completion"
    alias: dict[str, str] = {}
    if not isinstance(client, VENDORS):
        response = await _call_double(
            client, kind=kind, model=model_name, system=system, messages=messages,
            stream=stream, temperature=temperature, top_p=top_p, schema=schema,
            tools=tools, tool_choice=tool_choice, reasoning_effort=reasoning_effort,
        )
    else:
        tools, alias = _tools_for_vendor(tools)
        messages = _messages_for_vendor(messages, alias)
        if brand == "deepseek":
            response = await _call_deepseek(
                client, kind=kind, model=model_name, system=system, messages=messages,
                stream=stream, temperature=temperature, top_p=top_p, schema=schema,
                tools=tools, tool_choice=tool_choice, reasoning_effort=reasoning_effort,
                on_text=on_text if stream else None,
            )
        elif brand == "qwen":
            response = await _call_qwen(
                client, kind=kind, model=model_name, system=system, messages=messages,
                stream=stream, temperature=temperature, tools=tools,
                tool_choice=tool_choice, reasoning_effort=reasoning_effort,
                schema=schema, on_text=on_text if stream else None,
            )
        else:
            raise ValueError(f"unknown model brand {brand}")
    if isinstance(response, _Assembled):
        return _Transport(response=response.response, client=client, tool_alias=alias)
    if stream and _is_async_stream(response):
        # Drain on this loop. The assembler below does the same for a sync stream.
        assembler = _StreamAssembler(on_text) if on_text is not None else None
        folded: list[Any] = []
        async for item in response:
            if assembler is not None:
                assembler.feed(item)
            else:
                folded.append(item)
        body = assembler.result() if assembler is not None else folded
        return _Transport(response=body, client=client, tool_alias=alias)
    if stream:
        return _Transport(response=await _assemble_stream(response, on_text), client=client, tool_alias=alias)
    return _Transport(response=response, client=client, tool_alias=alias)


def _schema_required(schema: dict[str, Any] | None) -> set[str] | None:
    if not isinstance(schema, dict):
        return None
    node = schema.get("schema") if isinstance(schema.get("schema"), dict) else schema
    required = node.get("required") if isinstance(node, dict) else None
    if not isinstance(required, list):
        return None
    keys = {item for item in required if isinstance(item, str)}
    return keys or None


def _interpret(
    expect: Expect, raw: Any, alias: dict[str, str] | None = None,
    schema: dict[str, Any] | None = None,
) -> tuple[Any, str]:
    alias = alias or {}
    """解释三种不同格式的返回值，最终返回（结构化结果，原始文本）"""
    # 工具调用改写（po.draft -> po_draft)
    if expect == "tools":
        if isinstance(raw, AssistantTurn):
            if not alias:
                return raw, raw.content or ""
            restored = AssistantTurn(
                content=raw.content,
                tool_calls=[
                    ToolCall(id=c.id, name=_restore_tool_name(c.name, alias), arguments=c.arguments)
                    for c in raw.tool_calls
                ],
                prompt_tokens=raw.prompt_tokens,
                completion_tokens=raw.completion_tokens,
                cache_hit_tokens=raw.cache_hit_tokens,
                cache_miss_tokens=raw.cache_miss_tokens,
                cache_creation_tokens=raw.cache_creation_tokens,
            )
            return restored, raw.content or ""
        try:
            message = raw.choices[0].message
            if message is None:
                raise _bad_response("model did not return a message")
        except (AttributeError, IndexError, TypeError) as err:
            raise _bad_response("model did not return a message") from err
        calls = [
            ToolCall(
                id=call.id,
                name=_restore_tool_name(call.function.name, alias),
                arguments=_tool_arguments(call.function.arguments),
            )
            for call in (message.tool_calls or [])
        ]
        turn = AssistantTurn(content=message.content, tool_calls=calls)
        return turn, message.content or ""

    # 文本类型：非 string 返回 string。SDK 的回复对象也能迭代，但迭代出来的是字段，不是正文。
    if expect == "text":
        if isinstance(raw, str):
            return raw.strip(), raw.strip()
        if hasattr(raw, "output_text"):
            text = str(raw.output_text or "").strip()
            return text, text
        if hasattr(raw, "choices") or isinstance(raw, dict):
            text = _message_text(raw).strip()
            return text, text
        if hasattr(raw, "__iter__"):
            text = "".join(str(part) for part in raw).strip()
            return text, text
        text = _message_text(raw).strip()
        return text, text

    # 结构化 JSON：直接返回
    if isinstance(raw, dict) and "choices" not in raw and not hasattr(raw, "output_text"): # 没有 `choices` 键、也没有 `output_text` 属性：说明调用方直接拿到了已解析的对象，不用再解析
        return raw, json.dumps(raw, ensure_ascii=False)
    text = str(raw.output_text or "") if hasattr(raw, "output_text") else _message_text(raw)
    try:
        parsed = parse_model_json(text, _schema_required(schema))
    except json.JSONDecodeError as err:
        raise ModelOutputError("model did not return valid JSON", raw=text) from err
    if not isinstance(parsed, dict):
        raise ModelOutputError("model did not return a JSON object", raw=text)
    return parsed, text


def _activity_key(schema: dict[str, Any] | None, purpose: str | None) -> str | None:
    """schema 名优先。没有名字时才等于 purpose，避免月报的三个可选步骤合成一句。"""
    if isinstance(schema, dict):
        name = schema.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if purpose and str(purpose).strip():
        return str(purpose).strip()
    return None


def _budget(
    db: Any,
    run_id: str | None,
    step_id: str | None,
    purpose: str | None,
    *,
    call_id: str | None = None,
    activity_key: str | None = None,
) -> _Ledger | ModelResult | None:
    if db is None or not run_id or not step_id:
        return None
    spend = db.model_budget(run_id)
    if spend is None:
        return None
    check_run_control(spend)
    if purpose == "orchestrator.answer":
        return _Ledger(
            db=db, run_id=run_id, step_id=step_id, org_id=spend["org_id"],
            trace_id=spend["trace_id"], purpose=purpose,
            call_id=call_id, activity_key=activity_key,
        )
    over_calls = spend["max_model_calls"] is not None and spend["model_calls"] >= spend["max_model_calls"]
    # 折叠只跳过这一条 run 的 token 熔断。调用次数和组织日额度仍然拒绝。
    over_tokens = (
        purpose != "memory.fold"
        and spend["max_tokens"] is not None
        and spend["total_tokens"] >= spend["max_tokens"]
    )
    over_org = org_budget(db, spend["org_id"], run_id) == "over"
    if over_calls or over_tokens or over_org:
        scope = "org" if over_org else "run"
        db.append_run_event(spend["org_id"], run_id, StepEvent.MODEL_FAILED, {
            "purpose": purpose,
            "activity_key": activity_key,
            "call_id": call_id,
            "trace_id": spend["trace_id"],
            "error": EntryErrorCode.COST_BUDGET_EXCEEDED,
            "error_kind": "budget",
            "budget_scope": scope,
            "status": StepStatus.FAILED,
        })
        log.info(
            "model budget exceeded trace_id=%s run_id=%s scope=%s",
            spend["trace_id"], run_id, scope,
        )
        return ModelResult(
            brand="", model="", body=None, prompt_tokens=0, completion_tokens=0,
            usage_source="estimated", error=EntryErrorCode.COST_BUDGET_EXCEEDED,
            budget_scope=scope,
        )
    return _Ledger(
        db=db, run_id=run_id, step_id=step_id, org_id=spend["org_id"],
        trace_id=spend["trace_id"], purpose=purpose,
        call_id=call_id, activity_key=activity_key,
    )


def _ledger_payload(ledger: _Ledger, payload: dict[str, Any]) -> dict[str, Any]:
    from .context import activity_sections

    body = dict(payload)
    if ledger.call_id:
        body.setdefault("call_id", ledger.call_id)
    if ledger.activity_key:
        body.setdefault("activity_key", ledger.activity_key)
    titles = activity_sections()
    if titles and "sections" not in body:
        body["sections"] = list(titles)
    return body


def _note(ledger: _Ledger, event_type: str, payload: dict[str, Any]) -> None:
    ledger.db.append_run_event(ledger.org_id, ledger.run_id, event_type, _ledger_payload(ledger, payload))


def _request(
    model_name: str, system: str, messages: list[dict[str, Any]],
    schema: dict[str, Any] | None, tools: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    request: dict[str, Any] = {"model": model_name, "system": system, "messages": messages}
    if schema is not None:
        request["schema"] = schema
    if tools is not None:
        request["tools"] = tools
    return request


def _save(
    ledger: _Ledger | None,
    *,
    provider: str,
    model_name: str,
    system: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None,
    response: dict[str, Any],
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int | None,
    cache_miss_tokens: int | None,
    cache_creation_tokens: int | None,
    usage_source: str,
    latency_ms: int,
    status: str,
    error: Exception | None,
    event_payload: dict[str, Any] | None = None,
    close_step: bool = False,
) -> str | None:
    if ledger is None or not ledger.step_id:
        return None
    error_json = None
    if error is not None:
        error_json = to_error_json(error, provider=provider, model=model_name)
    row = ledger.db.insert_model_call(
        ledger.run_id, ledger.step_id,
        provider=provider,
        model=model_name,
        request=_request(model_name, system, messages, schema, tools),
        response=response,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        cache_hit_tokens=cache_hit_tokens,
        cache_miss_tokens=cache_miss_tokens,
        cache_creation_tokens=cache_creation_tokens,
        usage_source=usage_source,
        latency_ms=latency_ms,
        status=status,
        error=error_json,
        emit_event=event_payload is not None,
        event_payload=_ledger_payload(ledger, event_payload) if event_payload is not None else None,
        close_step=close_step,
    )
    if row is None:
        return None
    return str(row.get("id") or "") or None


def _cancelled(
    ledger: _Ledger | None, *, brand: str, model_name: str, system: str,
    messages: list[dict[str, Any]], schema: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None, started: float, purpose: str | None,
    reason: RunStopped,
) -> None:
    """取消仍要留下调用尝试与未知用量，不估算未完成输出，也不触发故障恢复。"""
    if ledger is None:
        return
    error_json = to_error_json(reason)
    try:
        _save(
            ledger, provider=brand, model_name=model_name, system=system, messages=messages,
            schema=schema, tools=tools, response={}, prompt_tokens=0, completion_tokens=0,
            cache_hit_tokens=None, cache_miss_tokens=None, cache_creation_tokens=None,
            usage_source="unknown", latency_ms=int((time.perf_counter() - started) * 1000),
            status=StepStatus.FAILED, error=reason, close_step=True,
            event_payload={
                "purpose": purpose, "trace_id": ledger.trace_id, "model": model_name,
                "brand": brand, "cancelled": True, "error": error_json["code"],
                "error_json": error_json, "error_kind": classify(reason).name,
                "usage_source": "unknown", "prompt_tokens": 0, "completion_tokens": 0,
            },
        )
    except Exception:
        # 落库异常不能覆盖原始取消，否则上层可能误走执行重试或模型降级。
        log.exception("记录模型取消失败 run_id=%s call_id=%s", ledger.run_id, ledger.call_id)


def _network_detail(exc: BaseException) -> tuple[str | None, list[str]]:
    """连接类错误记下阶段和异常类链，方便区分过期长连接、TLS 和读超时。"""
    chain: list[str] = []
    texts: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(type(current).__name__)
        texts.append(str(current).lower())
        current = current.__cause__ or current.__context__
    blob = " ".join(chain).lower() + " " + " ".join(texts)
    if any(token in blob for token in ("ssl", "tls", "certificate")):
        return "tls", chain
    if "timeout" in blob or "timed out" in blob:
        return "read", chain
    if any(token in blob for token in ("connect", "connection", "gaierror", "network")):
        return "connect", chain
    return None, chain


def _fail(
    ledger: _Ledger | None,
    *,
    brand: str,
    model_name: str,
    system: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None,
    client: Any,
    started: float,
    error: Exception,
    purpose: str | None,
    cause: BaseException | None = None,
) -> None:
    if ledger is None:
        return
    # 解析失败时模型已经写了正文。列是 JSON，原文放在 text 里，不能写成空对象。
    raw = getattr(error, "raw", None)
    text = raw if isinstance(raw, str) and raw else ""
    response = {"text": text} if text else {}
    prompt, completion, source, cache = _tokens(client, system, messages, text)
    call_id = _save(
        ledger, provider=brand, model_name=model_name, system=system, messages=messages,
        schema=schema, tools=tools, response=response, prompt_tokens=prompt, completion_tokens=completion,
        cache_hit_tokens=cache["cache_hit_tokens"], cache_miss_tokens=cache["cache_miss_tokens"],
        cache_creation_tokens=cache["cache_creation_tokens"],
        usage_source=source, latency_ms=int((time.perf_counter() - started) * 1000),
        status=StepStatus.FAILED, error=error,
    )
    payload: dict[str, Any] = {
        "purpose": purpose,
        "trace_id": ledger.trace_id,
        "model": model_name,
        "brand": brand,
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_hit_tokens": cache["cache_hit_tokens"],
        "cache_miss_tokens": cache["cache_miss_tokens"],
        "cache_creation_tokens": cache["cache_creation_tokens"],
        "usage_source": source,
        "status": StepStatus.FAILED,
        "step_id": ledger.step_id,
    }
    error_json = to_error_json(error, provider=brand, model=model_name)
    payload["error"] = error_json["code"]
    payload["error_json"] = error_json
    payload["error_kind"] = classify(error).name
    if isinstance(error, ModelOutputError):
        from .json_check import repair_will_retry

        if repair_will_retry():
            payload["will_retry"] = True
    phase, chain = _network_detail(cause or error)
    if phase is not None:
        payload["network_phase"] = phase
        payload["error_class_chain"] = chain
    if call_id:
        payload["model_call_id"] = call_id
    _note(ledger, StepEvent.MODEL_FAILED, payload)
    # 栈帧留着。写进日志的消息先脱敏，避免密钥跟着 traceback 的异常行出去。
    logged = cause or error
    try:
        redacted_exc = type(logged)(safe_text(logged))
    except Exception:
        redacted_exc = RuntimeError(safe_text(logged))
    log.error(
        "model.failed trace_id=%s run_id=%s model=%s error=%s cause_type=%s cause=%s",
        ledger.trace_id,
        ledger.run_id,
        model_name,
        safe_text(error),
        getattr(error, "cause_type", None) or type(cause or error).__name__,
        safe_text(getattr(error, "cause", None) or (str(cause) if cause is not None else "")),
        exc_info=(type(redacted_exc), redacted_exc, logged.__traceback__),
    )


def _capacity_failed(
    ledger: _Ledger | None, *, brand: str, model_name: str, purpose: str | None,
    error: Exception,
) -> None:
    """Record a refused provider entry without charging the model budget."""
    if ledger is None:
        return
    code = str(getattr(error, "code", None) or EntryErrorCode.RATE_LIMITED)
    payload: dict[str, Any] = {
        "purpose": purpose,
        "trace_id": ledger.trace_id,
        "model": model_name,
        "brand": brand,
        "error": code,
        "retryable": classify(error).retryable,
        "error_json": to_error_json(error, provider=brand, model=model_name),
        "status": StepStatus.FAILED,
        "step_id": ledger.step_id,
    }
    kind = getattr(error, "kind", None)
    if kind is not None:
        payload["kind"] = str(kind)
    payload["error_kind"] = classify(error).name
    _note(ledger, StepEvent.MODEL_FAILED, payload)


async def _call_model_once(
    model_name: str,
    *,
    brand: Brand,
    kind: Kind,
    client: Any | None = None,
    expect: Expect = "json",
    temperature: float | None = None,
    top_p: float | None = None,
    system: str = "",
    messages: list[dict[str, Any]] | None = None,
    schema: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: str | None = None,
    reasoning_effort: str | None = None,
    purpose: str | None = None,
    on_text: Callable[..., None] | None = None,
    db: Any | None = None,
    run_id: str | None = None,
    step_id: str | None = None,
) -> ModelResult:
    """Call one model and, when a run is passed, write its row, usage, and events.

    `brand` selects the vendor client. A test double is used as given. Over
    `max_model_calls` or `max_tokens` the vendor is not called. The result's
    `error` is `COST_BUDGET_EXCEEDED`. A null cap does not block the call.
    A full provider gate raises `ModelCapacityExceeded` so the worker can
    requeue the run instead of turning an empty model result into an answer.
    """
    if not str(model_name or "").strip():
        raise ValueError("model is required")

    # 传入 message，model，是否 over budget or rare limit
    messages = list(messages or [])
    used = client_for(brand, client)
    try:
        return await _call_model_once_open(
            model_name, brand=brand, kind=kind, used=used, expect=expect,
            temperature=temperature, top_p=top_p, system=system, messages=messages,
            schema=schema, tools=tools, tool_choice=tool_choice,
            reasoning_effort=reasoning_effort, purpose=purpose, on_text=on_text,
            db=db, run_id=run_id, step_id=step_id,
        )
    finally:
        # 只关这次 open_client 出来的 Qwen。DeepSeek 超时后线程可能还在用同步客户端。
        # last_usage 在 _call_model_once_open 里已经读完。
        if type(used).__name__ == "QwenClient" and used is not client:
            aclose = getattr(used, "aclose", None)
            if aclose is not None:
                await aclose()


async def _call_model_once_open(
    model_name: str,
    *,
    brand: Brand,
    kind: Kind,
    used: Any,
    expect: Expect,
    temperature: float | None,
    top_p: float | None,
    system: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None,
    tool_choice: str | None,
    reasoning_effort: str | None,
    purpose: str | None,
    on_text: Callable[..., None] | None,
    db: Any | None,
    run_id: str | None,
    step_id: str | None,
) -> ModelResult:
    brand = _ledger_brand(brand, used)
    call_id = uuid.uuid4().hex
    activity_key = _activity_key(schema, purpose)
    gate = _budget(
        db, run_id, step_id, purpose, call_id=call_id, activity_key=activity_key,
    )
    if isinstance(gate, ModelResult):
        return gate
    ledger = gate

    # 写入 model.started 事件
    if ledger is not None:
        _note(ledger, StepEvent.MODEL_STARTED, {
            "purpose": purpose,
            "trace_id": ledger.trace_id,
            "model": model_name,
            "brand": brand,
            "step_id": step_id,
        })
        log.info(
            "model.started trace_id=%s run_id=%s model=%s purpose=%s",
            ledger.trace_id, run_id, model_name, purpose,
        )

    started = time.perf_counter()
    ticket = None if brand == "fake" else breaker.acquire(brand)
    if ticket is not None and not ticket.allowed:
        # 下一次能不能探测由 Redis 的 TTL 决定。这一次请求不等。
        closed = ProviderError(brand, model_name, "circuit_open")
        _capacity_failed(
            ledger, brand=brand, model_name=model_name, purpose=purpose, error=closed,
        )
        raise closed

    held = acquire_model(brand)
    if held is None:
        breaker.release(ticket)
        busy = ModelCapacityExceeded(brand, model_name)
        _capacity_failed(
            ledger, brand=brand, model_name=model_name, purpose=purpose, error=busy,
        )
        raise busy

    generation_id = uuid.uuid4().hex

    def emit(text: str, *, reasoning: str | None = None) -> None:
        _emit_text(on_text, text, generation_id, reasoning)

    # 调用模型。连接或 TLS 失败先换一次新请求，再记入熔断。
    carried = None
    try:
        for attempt in (1, 2):
            try:
                carried = await _wait(_invoke(
                    brand=brand, model_name=model_name, kind=kind, expect=expect,
                    temperature=temperature, top_p=top_p, system=system, messages=messages,
                    schema=schema, tools=tools, tool_choice=tool_choice,
                    reasoning_effort=reasoning_effort, client=used,
                    on_text=emit if on_text is not None else None,
                ))
                break
            except asyncio.CancelledError as exc:
                # 取消只释放探测票，不改变厂商健康统计；审计记录仍必须结束。
                breaker.release(ticket)
                reason = exc.args[0] if exc.args and isinstance(exc.args[0], RunStopped) else RunStopped(cancelled=True)
                _cancelled(
                    ledger, brand=brand, model_name=model_name, system=system, messages=messages,
                    schema=schema, tools=tools, started=started, purpose=purpose, reason=reason,
                )
                raise
            except Exception as exc:
                error = _transport_error(exc, brand=brand, model_name=model_name, client=used)
                phase, _chain = _network_detail(error)
                if attempt == 1 and phase in {"connect", "tls"}:
                    log.info(
                        "model.connect_retry trace_id=%s model=%s phase=%s",
                        None if ledger is None else ledger.trace_id, model_name, phase,
                    )
                    continue
                _record_breaker(brand, error, ticket)
                _fail(
                    ledger, brand=brand, model_name=model_name, system=system, messages=messages,
                    schema=schema, tools=tools, client=used, started=started, error=error, purpose=purpose,
                    cause=exc,
                )
                raise
    finally:
        held.release()

    if held.lost:
        # 调用已经发出，但本地租约丢了。这不是厂商故障，只放开自己的探测票。
        breaker.release(ticket)
        lost = ModelCapacityExceeded(brand, model_name, "model lease was lost while calling the provider")
        _fail(
            ledger, brand=brand, model_name=model_name, system=system, messages=messages,
            schema=schema, tools=tools, client=used, started=started, error=lost, purpose=purpose,
        )
        raise lost

    if brand != "fake":
        breaker.record_success(ticket)

    finish_reason = _finish_reason(carried.response)
    _FINISH.set(finish_reason)
    if finish_reason == "length":
        _note_truncation(ledger, purpose)

    # 解释返回值
    try:
        body, text = _interpret(
            expect, carried.response, getattr(carried, "tool_alias", None), schema=schema,
        )
        reasoning = _extract_reasoning(carried.response)
    except Exception as exc:
        if isinstance(exc, ModelOutputError):
            exc.finish_reason = finish_reason
        _fail(
            ledger, brand=_ledger_brand(brand, carried.client), model_name=model_name,
            system=system, messages=messages, schema=schema, tools=tools, client=carried.client,
            started=started, error=exc, purpose=purpose, cause=exc,
        )
        raise
    streamed = kind == "chat_completion" and on_text is not None

    # 非流式回调：发送文本
    if on_text is not None and not streamed:
        emit(text, reasoning=reasoning)
    prompt, completion, source, cache = _tokens(carried.client, system, messages, text)

    # 记录模型数据
    brand = _ledger_brand(brand, carried.client) # 看是不是 FakeLLM
    response: dict[str, Any]
    if expect == "json" and isinstance(body, dict):
        response = {"json": body}
    elif expect == "tools":
        response = {"content": body.content, "tool_calls": [asdict(call) for call in body.tool_calls]}
    else:
        response = {"text": text}
    if reasoning:
        response["reasoning"] = reasoning
    call_id = _save(
        ledger, provider=brand, model_name=model_name, system=system, messages=messages,
        schema=schema, tools=tools, response=response, prompt_tokens=prompt, completion_tokens=completion,
        cache_hit_tokens=cache["cache_hit_tokens"], cache_miss_tokens=cache["cache_miss_tokens"],
        cache_creation_tokens=cache["cache_creation_tokens"],
        usage_source=source, latency_ms=int((time.perf_counter() - started) * 1000),
        status=StepStatus.SUCCEEDED, error=None,
    )
    from .json_check import take_repair_recovered

    tolerated = take_json_tolerance()
    recovered = take_repair_recovered()
    if ledger is not None:
        completed: dict[str, Any] = {
            "purpose": purpose,
            "trace_id": ledger.trace_id,
            "model": model_name,
            "brand": brand,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cache_hit_tokens": cache["cache_hit_tokens"],
            "cache_miss_tokens": cache["cache_miss_tokens"],
            "cache_creation_tokens": cache["cache_creation_tokens"],
            "usage_source": source,
            "status": StepStatus.SUCCEEDED,
            "step_id": step_id,
        }
        if call_id:
            completed["model_call_id"] = call_id
        if tolerated:
            completed["json_extra_data_tolerated"] = True
        if recovered:
            completed["recovered"] = True
        _note(ledger, StepEvent.MODEL_COMPLETED, completed)
        log.info(
            "model.completed trace_id=%s run_id=%s model=%s usage_source=%s",
            ledger.trace_id, run_id, model_name, source,
        )
    return ModelResult(
        brand=brand, model=model_name, body=body,
        prompt_tokens=prompt, completion_tokens=completion, usage_source=source,
        cache_hit_tokens=cache["cache_hit_tokens"], cache_miss_tokens=cache["cache_miss_tokens"],
        cache_creation_tokens=cache["cache_creation_tokens"],
        reasoning=reasoning,
        finish_reason=finish_reason,
    )


def _route_event(db: Any | None, run_id: str | None, event_type: str, payload: dict[str, Any]) -> None:
    """Write routing metadata through the existing run trace when available."""
    if db is None or not run_id:
        return
    spend = db.model_budget(run_id)
    if spend is None:
        return
    db.append_run_event(spend["org_id"], run_id, event_type, {
        **payload,
        "trace_id": spend["trace_id"],
        "routing_policy_version": ROUTING_POLICY_VERSION,
    })


def _route_budget_exceeded(db: Any | None, run_id: str | None, policy: Any) -> bool:
    """Enforce route-local caps. Quality-gate failures are not accepted calls."""
    if db is None or not run_id:
        return False
    spend = db.model_budget(run_id)
    if spend is None:
        return False
    trace = db.run_trace(spend["org_id"], run_id) or {}
    completed: list[dict[str, Any]] = []
    rejected = 0
    for event in trace.get("events") or []:
        payload = event.get("payload_json") or {}
        event_type = event.get("event_type")
        if event_type == StepEvent.MODEL_COMPLETED and payload.get("purpose") == policy.task:
            completed.append(payload)
        elif (
            event_type == StepEvent.MODEL_QUALITY_GATE_FAILED
            and payload.get("route_task") == policy.task
        ):
            rejected += 1
    accepted = max(0, len(completed) - rejected)
    if policy.max_model_calls is not None and accepted >= policy.max_model_calls:
        return True
    if policy.max_tokens is not None:
        used = sum(int(item.get("completion_tokens") or 0) for item in completed)
        if used >= policy.max_tokens:
            return True
    return False


async def call_model_async(*args: Any, **kwargs: Any) -> ModelResult:
    """Select a versioned route, record it in the trace, and fall back on transient errors."""
    from .context import fill_call_kwargs

    kwargs = fill_call_kwargs(kwargs)
    requested_model = str(args[0] if args else kwargs.get("model_name") or "")
    purpose = kwargs.get("purpose")
    policy = policy_for(
        purpose,
        requested_model=requested_model,
        requested_provider=str(kwargs.get("brand") or ""),
    )
    if policy is None:
        return await _wait(_call_model_once(*args, **kwargs))

    db = kwargs.get("db")
    run_id = kwargs.get("run_id")
    candidates = policy.candidates
    fallback_reason: tuple[RouteReason, str | None] = (RouteReason.PREVIOUS_CANDIDATE_FAILED, None)
    for index, candidate in enumerate(candidates):
        call_args = list(args)
        if call_args:
            call_args[0] = candidate.model
        else:
            kwargs["model_name"] = candidate.model
        call_kwargs = dict(kwargs)
        call_kwargs["brand"] = candidate.provider
        decision = RouteDecision.PRIMARY if index == 0 else RouteDecision.FALLBACK
        fallback_from = candidates[index - 1].model if index else None
        if policy.task != "orchestrator.answer" and _route_budget_exceeded(db, run_id, policy):
            return ModelResult(
                brand=candidate.provider,
                model=candidate.model,
                body=None,
                prompt_tokens=0,
                completion_tokens=0,
                usage_source="estimated",
                error=EntryErrorCode.COST_BUDGET_EXCEEDED,
                budget_scope="route",
            )
        _route_event(
            db, run_id,
            "model.route_selected" if index == 0 else "model.route_fallback",
            route_payload(
                policy, candidate, index=index, decision=decision,
                reason=(RouteReason.POLICY_PRIMARY if index == 0 else fallback_reason[0]),
                reason_detail=None if index == 0 else fallback_reason[1],
                fallback_from=fallback_from,
            ),
        )
        try:
            result = await _wait(_call_model_once(*call_args, **call_kwargs))
            if result.error is None:
                passed, quality_reason = quality_check(policy, result.body)
                if not passed:
                    _route_event(db, run_id, StepEvent.MODEL_QUALITY_GATE_FAILED, {
                        **route_payload(
                            policy, candidate, index=index, decision=decision,
                            reason=RouteReason.QUALITY_GATE_FAILED,
                            reason_detail=quality_reason, fallback_from=fallback_from,
                        ),
                        "quality_result": "failed",
                    })
                    raise ClassifiedError(
                        "quality_gate",
                        f"route quality gate failed: {quality_reason}",
                        code="QUALITY_GATE_FAILED",
                    )
            return result
        except Exception as exc:
            failure_kind = _route_failure_kind(exc)
            recovery = decide(to_error_json(exc), RecoveryContext(
                layer="route", remaining=len(candidates) - index - 1,
                fallback_on=tuple(policy.fallback_on),
            ))
            if db is not None and run_id:
                db.record_recovery_action(run_id, to_error_json(exc), recovery.record(
                    remaining=len(candidates) - index - 1,
                ))
            if recovery.action != "fallback":
                raise
            reason_map = {
                KIND_PROVIDER: RouteReason.PROVIDER_ERROR,
                KIND_CAPACITY: RouteReason.MODEL_CAPACITY,
                "quality_gate_failed": RouteReason.QUALITY_GATE_FAILED,
                KIND_INVALID_JSON: RouteReason.INVALID_JSON,
            }
            fallback_reason = (
                reason_map[failure_kind],
                getattr(exc, "kind", None) or str(exc),
            )
            continue
    raise RuntimeError(f"no model route available for {purpose or requested_model}")

def _route_failure_kind(exc: Exception) -> str | None:
    """这条错误对应 `fallback_on` 里的哪一组。`unknown` 对不上任何一组。"""
    return fallback_group(classify(exc).name)


def _unwrap(result: ModelResult) -> Any:
    if result.error == EntryErrorCode.COST_BUDGET_EXCEEDED:
        raise ModelBudgetExceeded(result.budget_scope or "run")
    return result.body


def _emit_text(
    on_text: Callable[..., None] | None,
    text: str,
    generation_id: str,
    reasoning: str | None = None,
) -> None:
    if on_text is None or (not text and not reasoning):
        return
    try:
        on_text(text, generation_id=generation_id, reasoning=reasoning)
    except TypeError:
        try:
            on_text(text, generation_id=generation_id)
        except TypeError:
            on_text(text)


def _transport_error(exc: Exception, *, brand: str, model_name: str, client: Any) -> Exception:
    if isinstance(exc, (ProviderError, ClassifiedError)):
        return exc
    if isinstance(client, VENDORS):
        observe_error(exc, boundary="provider", provider=brand, model=model_name, operation="model.call")
        return exc
    return exc


def _record_breaker(brand: str, error: Exception, ticket: breaker.CircuitTicket | None) -> None:
    """按策略表记熔断。不计入熔断时，只释放自己持有的探测票。"""
    if brand == "fake":
        return
    if kind_policy(classify(error).name).breaker:
        breaker.record_failure(ticket)
    else:
        breaker.release(ticket)


def _note_exhausted_call(db: Any | None, run_id: str | None, exc: JsonRepairExhausted) -> None:
    """修复次数用完后，把最近一次模型调用标成失败。这不是死信。"""
    if db is None or not run_id or not hasattr(db, "fail_latest_model_call"):
        return
    db.fail_latest_model_call(run_id, {"code": exc.code, "message": str(exc)})


async def deepseek_text_async(
    *, client: Any | None = None, system: str, messages: list[dict[str, Any]],
    temperature: float = 0,
    db: Any | None = None, run_id: str | None = None, step_id: str | None = None,
    purpose: str | None = None,
) -> str:
    """已经在事件循环里时，向 DeepSeek 要一段文字。不打开 JSON 模式。"""
    text = _unwrap(await call_model_async(
        DEEPSEEK_FLASH, brand="deepseek", kind="chat_completion", expect="text", temperature=temperature,
        reasoning_effort="none", system=system, messages=messages, client=client,
        db=db, run_id=run_id, step_id=step_id, purpose=purpose,
    ))
    return text or ""


async def qwen_text_async(
    *, client: Any | None = None, system: str, messages: list[dict[str, Any]],
    temperature: float = 0, on_text: Callable[..., None] | None = None,
    db: Any | None = None, run_id: str | None = None, step_id: str | None = None,
    purpose: str | None = None,
) -> str:
    """已经在事件循环里时，向 Qwen 要一段文字。"""
    text = _unwrap(await call_model_async(
        QWEN_PLAN, brand="qwen", kind="chat_completion", expect="text", temperature=temperature,
        reasoning_effort="none", system=system, messages=messages, client=client, on_text=on_text,
        db=db, run_id=run_id, step_id=step_id, purpose=purpose,
    ))
    return text or ""


async def qwen_json_async(
    *, client: Any | None = None, system: str, messages: list[dict[str, Any]],
    schema: dict[str, Any] | None = None, temperature: float = 0,
    db: Any | None = None, run_id: str | None = None, step_id: str | None = None,
    purpose: str | None = None,
) -> dict[str, Any]:
    """Official qwen3.7-flash. Thinking off. A schema is sent when the caller has one."""

    async def fetch(pending: list[dict[str, Any]]) -> Any:
        return _unwrap(await call_model_async(
            QWEN_PLAN, brand="qwen", kind="chat_completion", expect="json", temperature=temperature,
            system=system, messages=pending, schema=schema, reasoning_effort="none", client=client,
            db=db, run_id=run_id, step_id=step_id, purpose=purpose,
        ))

    try:
        from .context import bind_call_context, fill_call_kwargs

        with bind_call_context(**fill_call_kwargs({"db": db, "run_id": run_id, "step_id": step_id, "purpose": purpose})):
            return await repair_json_async(fetch, messages=messages, schema=schema, purpose=purpose)
    except Exception as exc:
        if isinstance(exc, JsonRepairExhausted):
            _note_exhausted_call(db, run_id, exc)
        raise


async def deepseek_json_async(
    *, client: Any | None = None, system: str, messages: list[dict[str, Any]],
    schema: dict[str, Any] | None = None, temperature: float = 0,
    db: Any | None = None, run_id: str | None = None, step_id: str | None = None,
    purpose: str | None = None,
) -> dict[str, Any]:
    """deepseek-flash, thinking off. A schema is sent when the caller has one."""

    async def fetch(pending: list[dict[str, Any]]) -> Any:
        return _unwrap(await call_model_async(
            DEEPSEEK_FLASH, brand="deepseek", kind="response", expect="json", temperature=temperature,
            system=system, messages=pending, schema=schema, reasoning_effort="none", client=client,
            db=db, run_id=run_id, step_id=step_id, purpose=purpose,
        ))

    try:
        from .context import bind_call_context, fill_call_kwargs

        with bind_call_context(**fill_call_kwargs({"db": db, "run_id": run_id, "step_id": step_id, "purpose": purpose})):
            return await repair_json_async(fetch, messages=messages, schema=schema, purpose=purpose)
    except Exception as exc:
        if isinstance(exc, JsonRepairExhausted):
            _note_exhausted_call(db, run_id, exc)
        raise

