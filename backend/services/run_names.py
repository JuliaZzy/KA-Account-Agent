"""Closed names for one harness iteration.
`agent_runs.status` is the run state machine. One loop iteration writes one
`agent_steps` row, and this module is the only place that chooses that row's
name. Agents do not invent labels.

`RunStatus` and `OutboxStatus` live here as well. The repository imports
`Database`, and `Database` is built from the modules that write these values,
so those modules import the enums from this file.

A tool iteration is named after the registered tool. A model iteration is
always `model`. Which agent owns the run stays on `agent_runs.run_type`， 
and that column only holds `RunType`: a purchase, a contract, a report, a data
query, a brand answer, a code fix, a repair, a reflection, a report review,
a report revision, a native or MCP tool, or one desk chat turn.
"""

from __future__ import annotations

import re
from enum import StrEnum

from .activity import TOOL_STARTED_DISPLAY

# `web_search`, and maybe later `po.lookup_sku`. Dots separate a domain from the tool. 
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*$")

# Listeners wake on this channel. The payload is the run id and nothing else.
RUN_EVENT_CHANNEL = "run_events"

class RunType(StrEnum):
    PO = "po"
    CONTRACT = "contract"
    REPORT = "report"
    DATA = "data"
    CODE = "code"
    BRAND = "brand"
    FIX = "fix"
    REFLECT = "reflect"
    REVIEW = "review"
    REVISE = "revise"
    CHAT = "chat"
    TOOL = "tool"
    OPEN = "open"

class StepType(StrEnum):
    MODEL = "model"
    TOOL = "tool"

class StepStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"

class ToolCallStatus(StrEnum):
    """`tool_calls.status`. `skipped_duplicate` is a loop result, not a column value."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RESPONSE_LOST = "response_lost"

class RunStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_USER = "waiting_for_user"
    WAITING_FOR_TASKS = "waiting_for_tasks"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


# A child in one of these still owns the wave. `waiting_for_user` does not:
# the parent may be reconciled while that child waits on a person.
LIVE_CHILD_STATUSES = (
    RunStatus.QUEUED,
    RunStatus.RUNNING,
    RunStatus.WAITING_FOR_TASKS,
)

class OutboxStatus(StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    QUEUED = "queued"

class ToolErrorCode(StrEnum):
    VALIDATION = "TOOL_VALIDATION_ERROR"
    NOT_FOUND = "TOOL_NOT_FOUND"
    PERMISSION_DENIED = "TOOL_PERMISSION_DENIED"
    IDEMPOTENCY_REQUIRED = "TOOL_IDEMPOTENCY_REQUIRED"
    TIMEOUT = "TOOL_TIMEOUT"
    RATE_LIMITED = "TOOL_RATE_LIMITED"
    UPSTREAM = "TOOL_UPSTREAM_ERROR"

def tool_error(code: ToolErrorCode | str, message: str, *, retryable: bool = False) -> dict[str, str | bool]:
    """The shape stored on a failed tool call. `code` is a `ToolErrorCode` value."""
    return {"code": str(code), "message": message, "retryable": retryable}


class EntryErrorCode(StrEnum):
    RATE_LIMITED = "RATE_LIMITED"
    COST_BUDGET_EXCEEDED = "COST_BUDGET_EXCEEDED"

class StepEvent(StrEnum):
    RUN_CREATED = "run.created"
    RUN_STARTED = "run.started"
    RUN_WAITING_FOR_USER = "run.waiting_for_user"
    RUN_WAITING_FOR_TASKS = "run.waiting_for_tasks"
    RUN_REQUEUED_BY_SWEEPER = "run.requeued_by_sweeper"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"
    RUN_RETRY_SCHEDULED = "run.retry_scheduled"
    RUN_RESUMED = "run.resumed"
    RUN_CANCEL_REQUESTED = "run.cancel_requested"
    RUN_ENQUEUED = "run.enqueued"
    RUN_QUEUE_STALE = "run.queue_stale"
    RUN_WAITING_REMINDER = "run.waiting_reminder"
    RUN_BUDGET_WARNING = "run.budget_warning"
    RUN_REPLY_UPDATED = "run.reply_updated"
    STEP_STARTED = "step.started"
    STEP_COMPLETED = "step.completed"
    STEP_FAILED = "step.failed"
    MODEL_STARTED = "model.started"
    MODEL_COMPLETED = "model.completed"
    MODEL_FAILED = "model.failed"
    MODEL_ROUTE_SELECTED = "model.route_selected"
    MODEL_ROUTE_FALLBACK = "model.route_fallback"
    MODEL_QUALITY_GATE_FAILED = "model.quality_gate_failed"
    MODEL_OUTPUT_TRUNCATED = "model.output_truncated"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    TOOL_MANUAL_REVIEW = "tool.manual_review"

MODEL_STEP_NAME = StepType.MODEL.value

# 抄到每一层 owner，聊天页才能看到嵌套的 model / step。路由和 quality gate 不抄。
# /trace 仍返回发出方 run 上的原事件。
PROJECTED_CHILD_EVENTS = frozenset({
    StepEvent.STEP_STARTED,
    StepEvent.STEP_COMPLETED,
    StepEvent.STEP_FAILED,
    StepEvent.MODEL_STARTED,
    StepEvent.MODEL_COMPLETED,
    StepEvent.MODEL_FAILED,
    StepEvent.TOOL_STARTED,
    StepEvent.TOOL_COMPLETED,
    StepEvent.TOOL_FAILED,
    StepEvent.RUN_RETRY_SCHEDULED,
})

# 工具和重试只在已经写好 activity 时才抄到父 run。
# 路由和 quality gate 只留在发出它们的那次 run 上，监控按原事件计数，不读父 run 上的抄本。
ACTIVITY_GATED_EVENTS = frozenset({
    StepEvent.TOOL_STARTED,
    StepEvent.TOOL_COMPLETED,
    StepEvent.TOOL_FAILED,
    StepEvent.RUN_RETRY_SCHEDULED,
})

PUBLIC_RUN_EVENTS = frozenset({
    StepEvent.RUN_CREATED,
    StepEvent.RUN_STARTED,
    StepEvent.STEP_STARTED,
    StepEvent.STEP_COMPLETED,
    StepEvent.MODEL_STARTED,
    StepEvent.MODEL_COMPLETED,
    StepEvent.MODEL_FAILED,
    StepEvent.TOOL_STARTED,
    StepEvent.TOOL_COMPLETED,
    StepEvent.TOOL_FAILED,
    StepEvent.TOOL_MANUAL_REVIEW,
    StepEvent.RUN_WAITING_FOR_USER,
    StepEvent.RUN_WAITING_FOR_TASKS,
    StepEvent.RUN_REQUEUED_BY_SWEEPER,
    StepEvent.RUN_COMPLETED,
    StepEvent.RUN_FAILED,
    StepEvent.RUN_CANCELLED,
    StepEvent.RUN_REPLY_UPDATED,
    StepEvent.RUN_RETRY_SCHEDULED,
})

# The page paints `display` and does not keep a second copy of these sentences.
# 没有 activity 时才用。模型步骤和 run.started 改由 activity 决定，这里不再填「正在思考」。
EVENT_DISPLAY: dict[str, str] = {
    StepEvent.RUN_WAITING_FOR_USER: "等待确认",
    StepEvent.TOOL_MANUAL_REVIEW: "结果不确定，需要人确认",
    StepEvent.RUN_REQUEUED_BY_SWEEPER: "任务中断，已自动继续",
    StepEvent.RUN_COMPLETED: "回复结束",
    StepEvent.RUN_FAILED: "这次没有完成",
    StepEvent.RUN_CANCELLED: "已停止",
}

# 读给页面时丢掉。库存原文仍在，/trace 不过滤。
PRIVATE_PAYLOAD_KEYS = frozenset({
    "purpose",
    "activity_key",
    "call_id",
    "parent_span_id",
    "prompt",
    "token",
    "tokens",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "reasoning",
    "error",
    "error_json",
    "traceback",
    "exc_type",
    "body",
    "available_at",
})


def event_display(event_type: str, payload: dict) -> str | None:
    """The sentence stored on a public event. Callers that already set `display` win."""
    if event_type == StepEvent.TOOL_STARTED:
        name = payload.get("tool_name")
        if isinstance(name, str):
            return TOOL_STARTED_DISPLAY.get(name)
        return None
    return EVENT_DISPLAY.get(event_type)

# Keys inside `checkpoints.state_json`.
CONTEXT_KEY = "context"
COMPLETED_TOOL_CALLS_KEY = "completed_tool_calls"
LAST_KEY = "last"

# `last` before any model call, after the first user message is stored.
LAST_INPUT = "user"
# `last` after the final model text is stored. 
LAST_REPLY = "assistant:reply"

def step_name(step_type: StepType | str, tool_name: str | None) -> str:
    """The only way to choose `agent_steps.name`"""
    kind = step_type if isinstance(step_type, StepType) else StepType(step_type)
    if kind is StepType.MODEL:
        if tool_name is not None:
            raise ValueError("a model step has no tool name.")
        return MODEL_STEP_NAME
    if tool_name is None or tool_name == MODEL_STEP_NAME or _TOOL_NAME.fullmatch(tool_name) is None:
        raise ValueError(f"Invalid tool name: {tool_name}")
    return tool_name

def checkpoint_last_before_tool(tool_name: str) -> str:
    """Stored before tool runs."""
    return f"assistant:tool_use:{step_name(StepType.TOOL, tool_name)}"

def checkpoint_last_after_tool(tool_name: str) -> str:
    """Stored after the tool result is back in the context."""
    return f"tool_result:{step_name(StepType.TOOL, tool_name)}"
