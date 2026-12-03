"""工具调用的唯一边界：隔离同步调用，统一超时和结构化失败。

同步线程不能被取消。超时或取消后先等线程退出，再交还控制权，避免后台调用与重试重叠。
因此同步工具还必须自行设置传输超时；这里的超时不承诺杀死线程。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from typing import Any

from ..resilience import ClassifiedError, observe_error, to_error_json
from ..resilience.decision import RecoveryContext, decide
from ..run_policy import RunStopped
from .tool_registry import Tool


async def execute_tool(
    tool: Tool, args: dict[str, Any], context: dict[str, Any], *, required: bool = False,
) -> dict[str, Any]:
    """执行一次。副作用失败绝不交给基础设施自动重放。"""
    pending = None
    deadline = asyncio.timeout(tool.timeout_seconds)
    try:
        if inspect.iscoroutinefunction(tool.fn):
            async with deadline:
                raw = await tool.fn(args, context=context)
        else:
            pending = asyncio.create_task(asyncio.to_thread(tool.fn, args, context=context))
            async with deadline:
                raw = await asyncio.shield(pending)
                if inspect.isawaitable(raw):
                    raw = await raw
    except BaseException as exc:
        if pending is not None and not pending.done():
            # 等同步 I/O 真正退出，才允许当前任务结束或重新入队。
            with contextlib.suppress(Exception):
                await asyncio.shield(pending)
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, TimeoutError) and deadline.expired():
            observe_error(exc, boundary="tool", operation="tool.timeout")
        if required or isinstance(exc, RunStopped) or not tool.side_effect:
            raise
        error = to_error_json(exc)
        decision = decide(error, RecoveryContext(layer="tool", side_effect=tool.side_effect,
                                                uncertain=tool.side_effect))
        if decision.action == "manual_review":
            error["manual_review"] = True
        error["handling"] = decision.record(remaining=0)
        raw = {"ok": False, "data": None, "error": error["message"], "error_json": error}
    if not isinstance(raw, dict):
        return {"ok": True, "data": raw}
    if raw.get("ok", True) is not False and not raw.get("error"):
        return raw
    error = raw.get("error_json")
    if not isinstance(error, dict):
        error = to_error_json(ClassifiedError("tool_error", str(raw.get("error") or "工具调用失败")))
    if not tool.side_effect:
        # 保留原始结构，供 worker 统一决策和记录。
        raise ToolExecutionError(error)
    decision = decide(error, RecoveryContext(layer="tool", side_effect=True))
    error = {**error, "handling": decision.record(remaining=0)}
    if decision.action == "manual_review":
        error["manual_review"] = True
    return {**raw, "ok": False, "error_json": error}


class ToolExecutionError(ClassifiedError):
    """携带工具已声明的结构化故障。"""

    boundary = "tool"

    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(str(error.get("kind") or "unknown"), str(error.get("message") or "工具调用失败"), code=error.get("code"))
        self.error_json = error
        self.scope = error.get("scope")


async def isolated_sync(fn, *args):
    """异步工具内部的同步 I/O 也必须在取消时等待实际退出。"""
    pending = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await asyncio.shield(pending)
        raise
