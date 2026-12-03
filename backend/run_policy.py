"""所有 Run 共用的持久化预算与截止时间规则，与父子身份、模型路由无关。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .resilience.errors import ClassifiedError


@dataclass(frozen=True)
class RunBudget:
    max_model_calls: int = 16
    max_tokens: int = 64_000
    max_duration_seconds: int = 300


CHAT_MAX_DURATION_SECONDS = 7200
RUN_BUDGETS = {
    "chat": RunBudget(8, 32_000, CHAT_MAX_DURATION_SECONDS),
    "open": RunBudget(4, 8_000, 120),
    "po": RunBudget(16, 64_000, 300),
    "contract": RunBudget(96, 192_000, 900),
    "report": RunBudget(96, 192_000, 900),
    "review": RunBudget(32, 96_000, 600),
    "revise": RunBudget(32, 96_000, 600),
    "data": RunBudget(16, 64_000, 180),
    "brand": RunBudget(8, 32_000, 180),
    "tool": RunBudget(16, 64_000, 300),
}


def run_budget_for(run_type: str | None) -> RunBudget:
    """未登记类型使用有限的默认预算，不能静默变成无限执行。"""
    return RUN_BUDGETS.get(str(run_type or ""), RunBudget())


def run_deadline(run: dict[str, Any]) -> datetime | None:
    """优先读取持久化截止时间，旧记录兼容已开始的时长预算。"""
    deadline = run.get("deadline_at")
    if isinstance(deadline, datetime):
        return deadline
    started, cap = run.get("started_at"), run.get("max_duration_seconds")
    if isinstance(started, datetime) and cap is not None:
        return started + timedelta(seconds=int(cap))
    return None


def expired(run: dict[str, Any], now: datetime) -> bool:
    deadline = run_deadline(run)
    return deadline is not None and now >= deadline


class RunStopped(ClassifiedError):
    """执行守卫发现取消、终态或截止时间已到，由 worker 按统一出口收尾。"""

    kind = "permanent"
    boundary = "run_control"

    def __init__(self, *, cancelled: bool) -> None:
        self.cancelled = cancelled
        super().__init__(message="run cancelled" if cancelled else "run deadline exceeded",
                         code="RUN_CANCELLED" if cancelled else "COST_BUDGET_EXCEEDED")
