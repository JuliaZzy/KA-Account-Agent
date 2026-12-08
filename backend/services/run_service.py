"""Business rules for the exercise Run API.

Routes call these functions. Status changes and event names are decided here. Creating a run
writes the run, `run.created`, and the outbox row in one repository call.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from ..db import Database, InvalidRunTransition, utcnow
from ..repositories.run_repository import (
    RUN_TERMINAL_STATUSES,
    RunStatus,
    count_agent_runs,
    count_recent_run_notices,
    create_agent_run,
    failed_model_calls_under_runs,
    failed_steps_under_runs,
    find_run_by_id,
    find_run_by_idempotency_key,
    list_agent_runs,
    list_run_events,
    load_span_parts,
    request_run_cancel,
    run_family,
    run_trace,
    step_errors,
    tool_calls_under_runs,
    transition_run,
)
from .activity import PUBLIC_ACTIVITY_KEYS
from .run_alerts import FAILED_EVENT_TYPES, annotate_failed_events, attach_run_alerts
from .run_names import PRIVATE_PAYLOAD_KEYS, PUBLIC_RUN_EVENTS, RunType
from .timeline import describe_span, present_detail, rows_to_spans


class AppError(Exception):
    """A business failure with a stable code and an HTTP status."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


def dispose_dead_letter(db: Database, org_id: str, user_id: str, job_id: str, action: str, note: str) -> dict:
    """处置只影响本经销商的死信，冲突不能覆盖已完成的人工决定。"""
    if not note.strip():
        raise AppError(422, "DISPOSITION_NOTE_REQUIRED", "请填写处置原因")
    try:
        row = db.dispose_dead_letter(org_id, user_id, job_id, action, note.strip())
    except ValueError as exc:
        raise AppError(409, "DEAD_LETTER_DISPOSITION_CONFLICT", str(exc)) from exc
    if row is None:
        raise AppError(404, "DEAD_LETTER_NOT_FOUND", "死信不存在")
    return row


def _require_run(db: Database, org_id: str, run_id: str) -> dict[str, Any]:
    run = find_run_by_id(db, org_id, run_id)
    if run is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    return run

def _transition_rejected(exc: InvalidRunTransition) -> AppError:
    if exc.from_status in RUN_TERMINAL_STATUSES:
        return AppError(409, "RUN_ALREADY_TERMINAL", "Run is already in a terminal state")
    if exc.to_status == RunStatus.QUEUED:
        return AppError(409, "RUN_NOT_WAITING_FOR_USER", "Run is not waiting for user")
    return AppError(409, "INVALID_RUN_TRANSITION", f"Cannot move a run from {exc.from_status} to {exc.to_status}")

def _request_cancel(
    db: Database, org_id: str, run_id: str, reason: str | None = None
) -> dict[str, Any]:
    updated = request_run_cancel(db, org_id, run_id, reason)
    if updated is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    if updated["status"] in RUN_TERMINAL_STATUSES:
        raise AppError(409, "RUN_ALREADY_TERMINAL", "Run is already in a terminal state")
    return updated

def create_run(
    db: Database,
    org_id: str,
    user_id: str,
    run_type: str,
    idempotency_key: str,
    run_input: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    try:
        RunType(run_type)
    except ValueError:
        raise AppError(
            422, 
            "INVALID_RUN_TYPE", 
            "Invalid run type"
        ) from None 
    existing = find_run_by_idempotency_key(db, org_id, idempotency_key)
    if existing is not None:
        return existing, False
    from .entry_guard import admit_backlog

    admit_backlog(db, org_id, user_id, run_type)
    return create_agent_run(db, org_id, user_id, run_type, idempotency_key, run_input)


def rerun(
    db: Database,
    org_id: str,
    user_id: str,
    run_id: str,
    idempotency_key: str,
    run_input: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Start a new queued run from an existing one. The parent row is left as it is."""
    parent = find_run_by_id(db, org_id, run_id)
    if parent is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    existing = find_run_by_idempotency_key(db, org_id, idempotency_key)
    if existing is not None:
        return existing, False
    from .entry_guard import admit_backlog

    admit_backlog(db, org_id, user_id, parent["run_type"])
    copied = parent["input_json"] if run_input is None else run_input
    return create_agent_run(
        db, org_id, user_id, parent["run_type"], idempotency_key, copied, parent["id"],
    )


def get_run(db: Database, org_id: str, run_id: str) -> dict[str, Any]:
    run = _require_run(db, org_id, run_id)
    if run["status"] == RunStatus.QUEUED:
        run["queue_ahead"] = db.queue_ahead(org_id, run["user_id"], run["queued_at"], run["id"])
    return run


def event_cursor(after: int | None, last_event_id: str | None) -> int:
    """`after` wins. Otherwise the `Last-Event-ID` header. Neither means 0."""
    if after is not None:
        if after < 0:
            raise AppError(422, "VALIDATION_ERROR", "after must be zero or greater")
        return after
    if last_event_id is None or last_event_id == "":
        return 0
    try:
        cursor = int(last_event_id)
    except ValueError:
        raise AppError(422, "VALIDATION_ERROR", "Last-Event-ID must be an integer") from None
    if cursor < 0:
        raise AppError(422, "VALIDATION_ERROR", "Last-Event-ID must be zero or greater")
    return cursor


def _public_event(row: dict[str, Any]) -> dict[str, Any]:
    payload = row.get("payload_json") if isinstance(row.get("payload_json"), dict) else {}
    copied = dict(row)
    if isinstance(payload.get("activity"), dict):
        visible = {key: value for key, value in payload.items() if key in PUBLIC_ACTIVITY_KEYS}
    else:
        visible = {key: value for key, value in payload.items() if key not in PRIVATE_PAYLOAD_KEYS}
    copied["payload_json"] = visible
    return copied


def list_events(db: Database, org_id: str, run_id: str, after: int = 0) -> list[dict[str, Any]]:
    """Public events after `after`. Trace still returns the stored rows."""
    events = list_run_events(db, org_id, run_id, after)
    if events is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    return [_public_event(row) for row in events if row.get("event_type") in PUBLIC_RUN_EVENTS]


def cancel_run(db: Database, org_id: str, run_id: str, reason: str | None = None) -> dict[str, Any]:
    run = _require_run(db, org_id, run_id)
    if run["status"] in RUN_TERMINAL_STATUSES:
        raise AppError(409, "RUN_ALREADY_TERMINAL", "Run is already in a terminal state")
    if run["status"] == RunStatus.RUNNING:
        return _request_cancel(db, org_id, run["id"], reason)
    payload: dict[str, Any] = {}
    if reason:
        payload["reason"] = reason
    try:
        updated = transition_run(
            db, org_id, run["id"], RunStatus.CANCELLED, payload,
            from_status=frozenset({RunStatus.QUEUED, RunStatus.WAITING_FOR_USER, RunStatus.WAITING_FOR_TASKS}),
        )
    except InvalidRunTransition as e:
        if e.from_status == RunStatus.RUNNING:
            return _request_cancel(db, org_id, run["id"], reason)
        raise _transition_rejected(e) from e
    if updated is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    return updated

def resume_run(
    db: Database, org_id: str, run_id: str, run_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run = _require_run(db, org_id, run_id)
    if run["status"] != RunStatus.WAITING_FOR_USER:
        raise AppError(409, "RUN_NOT_WAITING_FOR_USER", "Run is not waiting for user")
    payload: dict[str, Any] = {}
    if run_input is not None:
        payload["input"] = run_input
    try:
        updated = transition_run(db, org_id, run["id"], RunStatus.QUEUED, payload, from_status=frozenset({RunStatus.WAITING_FOR_USER}))
    except InvalidRunTransition as e:
        raise _transition_rejected(e) from e
    if updated is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
        
    from .dispatcher import dispatch_pending

    dispatch_pending(db)
    return updated

def repair_run(
    db: Database,
    org_id: str,
    user_id: str,
    run_id: str,
    *,
    reason: str,
    before: dict[str, Any],
    after: dict[str, Any],
) -> dict[str, Any]:
    """A person changed stored data. Only an audit row is written."""
    updated = db.record_repair(
        org_id, run_id, user_id, reason=reason, before=before, after=after,
    )
    if updated is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    return updated


RUN_NOTICE_WINDOW = timedelta(hours=1)


def count_run_notices(db: Database, org_id: str) -> dict[str, int]:
    """最近一小时内创建的父 run。数字在库里一次算完，不把 run 正文拉出来。"""
    counts = count_recent_run_notices(db, org_id, since=utcnow() - RUN_NOTICE_WINDOW)
    return {**counts, "window_hours": int(RUN_NOTICE_WINDOW.total_seconds() // 3600)}


def count_runs(
    db: Database, org_id: str, *, user_id: str | None, status: str | None,
) -> int:
    return count_agent_runs(db, org_id, user_id=user_id, status=status)


def list_runs(
    db: Database, org_id: str, *, user_id: str | None, status: str | None, limit: int, offset: int = 0,
) -> list[dict[str, Any]]:
    runs = list_agent_runs(db, org_id, user_id=user_id, status=status, limit=limit, offset=offset)
    run_ids = [str(run["id"]) for run in runs]
    calls = tool_calls_under_runs(db, org_id, run_ids)
    steps = failed_steps_under_runs(db, org_id, run_ids)
    model_calls = failed_model_calls_under_runs(db, org_id, run_ids)
    return attach_run_alerts(runs, calls, steps, model_calls)


def _bare_failed_step_id(event: dict[str, Any]) -> str:
    """失败事件还没带上 error 时，返回可以回表的 step_id。"""
    if event.get("event_type") not in FAILED_EVENT_TYPES:
        return ""
    payload = event.get("payload_json")
    if not isinstance(payload, dict) or payload.get("error") or payload.get("message"):
        return ""
    step_id = payload.get("step_id")
    return step_id if isinstance(step_id, str) else ""


def get_timeline(db: Database, org_id: str, run_id: str) -> dict[str, Any]:
    family = run_family(db, org_id, run_id)
    if family is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    return rows_to_spans(family)


def get_span_detail(db: Database, org_id: str, run_id: str, span_id: str) -> dict[str, Any]:
    parts = load_span_parts(db, org_id, run_id, span_id)
    if parts is None:
        raise AppError(404, "SPAN_NOT_FOUND", "Span not found")
    presented = present_detail(describe_span(parts))
    return {"spanId": span_id, "runId": run_id, "kind": parts["kind"], **presented}


def get_trace(db: Database, org_id: str, run_id: str) -> dict[str, Any]:
    trace = run_trace(db, org_id, run_id)
    if trace is None:
        raise AppError(404, "RUN_NOT_FOUND", "Run not found")
    events = trace.get("events") or []
    missing = [step_id for step_id in (_bare_failed_step_id(event) for event in events) if step_id]
    if missing:
        trace = {**trace, "events": annotate_failed_events(events, step_errors(db, org_id, missing))}
    return trace
