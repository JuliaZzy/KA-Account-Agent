"""统一执行守卫：父子 Run 共用截止时间、取消检查及协程退出等待。"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from typing import Any

from ..db import Database, utcnow
from ..run_policy import RunStopped, expired

CONTROL_POLL_SECONDS = 0.5
TERMINAL = {"succeeded", "failed", "cancelled"}


def check_run_control(run: dict[str, Any]) -> None:
    """在调用边界检查同一份持久化状态，取消优先于超时。"""
    if run.get("cancel_requested_at") or run.get("status") in TERMINAL:
        raise RunStopped(cancelled=True)
    if expired(run, utcnow()):
        raise RunStopped(cancelled=False)


async def run_with_control(db: Database, run: dict[str, Any], awaitable: Any) -> Any:
    """运行协程期间定期检查数据库，取消后等待清理完成才交还 worker。"""
    # 先检查再调度，避免已取消任务在第一次数据库检查期间抢先发送 I/O。
    try:
        current = await asyncio.to_thread(db.find_agent_run_by_id, str(run["id"]))
        if current is None:
            raise RunStopped(cancelled=True)
        check_run_control(current)
    except BaseException:
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise
    task = asyncio.ensure_future(awaitable)
    stop_reason: RunStopped | None = None
    try:
        while True:
            current = await asyncio.to_thread(db.find_agent_run_by_id, str(run["id"]))
            if current is None:
                raise RunStopped(cancelled=True)
            check_run_control(current)
            done, _ = await asyncio.wait({task}, timeout=CONTROL_POLL_SECONDS)
            if done:
                # 最后再校验一次，避免父任务刚结束时提交迟到结果。
                current = await asyncio.to_thread(db.find_agent_run_by_id, str(run["id"]))
                if current is None:
                    raise RunStopped(cancelled=True)
                # 主动暂停时仍允许处理器正常返回。
                if current.get("status") not in TERMINAL:
                    check_run_control(current)
                return task.result()
    except RunStopped as exc:
        stop_reason = exc
        raise
    finally:
        if not task.done():
            # 把统一守卫的停止原因带给模型等边界，避免截止时间被记成普通取消。
            task.cancel(stop_reason)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
