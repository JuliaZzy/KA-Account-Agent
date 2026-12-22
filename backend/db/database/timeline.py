"""一家 run 的只读时间线。不写状态，也不把大 JSON 带出查询。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import case, func, or_, select

from .. import orm

_FAMILY_LIMIT = 500
_WALK_LIMIT = 10
_RUN_COLUMNS = (
    orm.AgentRun.id,
    orm.AgentRun.run_type,
    orm.AgentRun.status,
    orm.AgentRun.owner_run_id,
    orm.AgentRun.trace_id,
    orm.AgentRun.created_at,
    orm.AgentRun.queued_at,
    orm.AgentRun.started_at,
    orm.AgentRun.ended_at,
    orm.AgentRun.input_json["task_id"].astext.label("task_id"),
    func.coalesce(
        orm.AgentRun.input_json["tool_name"].astext,
        orm.AgentRun.input_json["name"].astext,
    ).label("tool_name"),
    orm.AgentRun.error_json["code"].astext.label("error_code"),
)


def _event_payload():
    payload = orm.RunEvent.payload_json
    error_code = func.coalesce(
        payload["error_json"]["code"].astext,
        payload["error"]["code"].astext,
        case(
            (func.jsonb_typeof(payload["error"]) == "string", payload["error"].astext),
            else_=None,
        ),
    )
    return func.jsonb_strip_nulls(func.jsonb_build_object(
        "activity", payload["activity"],
        "call_id", payload["call_id"],
        "model_call_id", payload["model_call_id"],
        "projected_from", payload["projected_from"],
        "error_code", error_code,
        "kind", payload["kind"],
        "decision", payload["decision"],
        "reason", payload["reason"],
        "reason_detail", payload["reason_detail"],
        "selected_model", payload["selected_model"],
        "selected_provider", payload["selected_provider"],
        "route_task", payload["route_task"],
        "fallback_from", payload["fallback_from"],
    ))


class TimelineMixin:
    def run_family(self, org_id: str, run_id: str) -> dict[str, Any] | None:
        """从任意一条 run 走到根，再取出整家。别的 org 的行不进来。"""
        with self.tx() as s:
            server_now = s.scalar(select(func.now()))
            start = _one_run(s, org_id, run_id)
            if start is None:
                return None
            truncated = False
            seen = {str(start["id"])}
            current = start
            for _ in range(_WALK_LIMIT):
                owner_id = current.get("owner_run_id")
                if not isinstance(owner_id, str) or not owner_id:
                    break
                if owner_id in seen:
                    truncated = True
                    break
                parent = _one_run(s, org_id, owner_id)
                if parent is None:
                    truncated = True
                    break
                seen.add(str(parent["id"]))
                current = parent
            else:
                if current.get("owner_run_id"):
                    truncated = True
            root = current
            # 向上走过的 id 不能挡向下展开，否则从子 run 进入会把整条祖先链跳过。
            family = [root]
            included = {str(root["id"])}
            frontier = [str(root["id"])]
            while frontier and not truncated:
                children = s.execute(
                    select(*_RUN_COLUMNS)
                    .where(
                        orm.AgentRun.owner_run_id.in_(frontier),
                        orm.AgentRun.org_id == org_id,
                    )
                    .order_by(orm.AgentRun.created_at, orm.AgentRun.id)
                ).mappings().all()
                frontier = []
                for child in children:
                    child_id = str(child["id"])
                    if child_id in included:
                        continue
                    if len(family) >= _FAMILY_LIMIT:
                        truncated = True
                        frontier = []
                        break
                    included.add(child_id)
                    family.append(dict(child))
                    frontier.append(child_id)
            if str(start["id"]) not in included and len(family) < _FAMILY_LIMIT:
                family.append(start)
                included.add(str(start["id"]))
            ids = [str(row["id"]) for row in family]
            return {
                "root_run_id": str(root["id"]),
                "requested_run_id": run_id,
                "server_now": server_now,
                "truncated": truncated,
                "runs": [dict(row) for row in family],
                "steps": _rows(s, _steps(ids)),
                "events": _event_rows(s, ids),
                "model_calls": _rows(s, _model_calls(ids)),
                "tool_calls": _rows(s, _tool_calls(ids)),
                "usage_records": _rows(s, _usage(ids)),
            }

    def load_span_parts(self, org_id: str, run_id: str, span_id: str) -> dict[str, Any] | None:
        """按 span id 前缀取详情原料。不属于这条 run、或前缀未知，返回 None。"""
        prefix, _, rest = span_id.partition(":")
        if prefix not in {"run", "step", "model", "tool", "wait"} or not rest:
            return None
        with self.tx() as s:
            run = s.scalars(
                select(orm.AgentRun).where(orm.AgentRun.id == run_id, orm.AgentRun.org_id == org_id)
            ).first()
            if run is None:
                return None
            if prefix == "run":
                if rest != run_id:
                    return None
                return {"kind": "run", "run": _run_summary(run), "dead_letters": _dead_letters(s, run_id)}
            if prefix == "step":
                owner, _, index = rest.rpartition(":")
                if owner != run_id or not index.isdigit():
                    return None
                step = s.scalars(
                    select(orm.AgentStep).where(
                        orm.AgentStep.run_id == run_id,
                        orm.AgentStep.step_index == int(index),
                    )
                ).first()
                if step is None:
                    return None
                return {"kind": "step", "step": _step_summary(step)}
            if prefix == "wait":
                owner, _, number = rest.rpartition(":")
                if owner != run_id or not number:
                    return None
                events = _typed_events(s, run_id, ("run.retry_scheduled", "recovery.decided"))
                if not _wait_exists(events, run_id, number):
                    return None
                return {"kind": "wait", "number": number, "events": events}
            if prefix == "tool":
                row = s.scalars(
                    select(orm.ToolCall).where(orm.ToolCall.id == rest, orm.ToolCall.run_id == run_id)
                ).first()
                if row is None:
                    return None
                return {"kind": "tool", "tool_call": _tool_summary(row)}
            events = _typed_events(s, run_id, (
                "model.started", "model.completed", "model.failed",
                "model.route_selected", "model.route_fallback",
            ))
            row = _model_row(s, run_id, rest, events)
            if row is None and not any(
                event.get("call_id") == rest and event["event_type"] == "model.started" for event in events
            ):
                return None
            usage = None
            if row is not None:
                usage = s.execute(
                    select(
                        orm.UsageRecord.estimated_cost_cents,
                        orm.UsageRecord.model,
                        orm.UsageRecord.created_at,
                    ).where(
                        orm.UsageRecord.run_id == run_id,
                        orm.UsageRecord.created_at == row["created_at"],
                        orm.UsageRecord.model == row["model"],
                    )
                ).mappings().all()
            return {
                "kind": "model",
                "call_id": rest,
                "model_call": None if row is None else dict(row),
                "events": events,
                "usage": [dict(item) for item in usage] if usage else [],
            }


def _one_run(s: Any, org_id: str, run_id: str) -> dict[str, Any] | None:
    row = s.execute(
        select(*_RUN_COLUMNS).where(orm.AgentRun.id == run_id, orm.AgentRun.org_id == org_id)
    ).mappings().first()
    return None if row is None else dict(row)


def _rows(s: Any, query: Any) -> list[dict[str, Any]]:
    return [dict(row) for row in s.execute(query).mappings().all()]


def _steps(ids: list[str]):
    return (
        select(
            orm.AgentStep.id,
            orm.AgentStep.run_id,
            orm.AgentStep.step_index,
            orm.AgentStep.step_type,
            orm.AgentStep.name,
            orm.AgentStep.status,
            orm.AgentStep.started_at,
            orm.AgentStep.ended_at,
            orm.AgentStep.error_json["code"].astext.label("error_code"),
        )
        .where(orm.AgentStep.run_id.in_(ids))
        .order_by(orm.AgentStep.run_id, orm.AgentStep.step_index)
    )


def _model_calls(ids: list[str]):
    return (
        select(
            orm.ModelCall.id,
            orm.ModelCall.run_id,
            orm.ModelCall.step_id,
            orm.ModelCall.provider,
            orm.ModelCall.model,
            orm.ModelCall.status,
            orm.ModelCall.prompt_tokens,
            orm.ModelCall.completion_tokens,
            orm.ModelCall.latency_ms,
            orm.ModelCall.created_at,
            orm.ModelCall.error_json["code"].astext.label("error_code"),
        )
        .where(orm.ModelCall.run_id.in_(ids))
        .order_by(orm.ModelCall.created_at, orm.ModelCall.id)
    )


def _tool_calls(ids: list[str]):
    return (
        select(
            orm.ToolCall.id,
            orm.ToolCall.run_id,
            orm.ToolCall.step_id,
            orm.ToolCall.tool_name,
            orm.ToolCall.status,
            orm.ToolCall.latency_ms,
            orm.ToolCall.started_at,
            orm.ToolCall.ended_at,
            orm.ToolCall.created_at,
            orm.ToolCall.error_json["code"].astext.label("error_code"),
        )
        .where(orm.ToolCall.run_id.in_(ids))
        .order_by(orm.ToolCall.created_at, orm.ToolCall.id)
    )


def _usage(ids: list[str]):
    return select(
        orm.UsageRecord.run_id,
        orm.UsageRecord.model,
        orm.UsageRecord.created_at,
        orm.UsageRecord.estimated_cost_cents,
        orm.UsageRecord.prompt_tokens,
        orm.UsageRecord.completion_tokens,
    ).where(orm.UsageRecord.run_id.in_(ids))


def _event_rows(s: Any, ids: list[str]) -> list[dict[str, Any]]:
    payload = orm.RunEvent.payload_json
    projected = payload["projected_from"].astext
    rows = s.execute(
        select(
            orm.RunEvent.run_id,
            orm.RunEvent.sequence,
            orm.RunEvent.event_type,
            orm.RunEvent.created_at,
            _event_payload().label("slim"),
        )
        .where(
            orm.RunEvent.run_id.in_(ids),
            or_(projected.is_(None), projected == "", projected == orm.RunEvent.run_id),
        )
        .order_by(orm.RunEvent.run_id, orm.RunEvent.sequence)
    ).mappings().all()
    events = []
    for row in rows:
        slim = row["slim"] if isinstance(row["slim"], dict) else {}
        events.append({
            "run_id": row["run_id"],
            "sequence": row["sequence"],
            "event_type": row["event_type"],
            "created_at": row["created_at"],
            "activity": slim.get("activity"),
            "call_id": slim.get("call_id"),
            "model_call_id": slim.get("model_call_id"),
            "projected_from": slim.get("projected_from"),
            "error_code": slim.get("error_code"),
            "kind": slim.get("kind"),
            "decision": slim.get("decision"),
            "reason": slim.get("reason"),
            "reason_detail": slim.get("reason_detail"),
            "selected_model": slim.get("selected_model"),
            "selected_provider": slim.get("selected_provider"),
            "route_task": slim.get("route_task"),
            "fallback_from": slim.get("fallback_from"),
        })
    return events


def _typed_events(s: Any, run_id: str, types: tuple[str, ...]) -> list[dict[str, Any]]:
    rows = s.execute(
        select(
            orm.RunEvent.sequence,
            orm.RunEvent.event_type,
            orm.RunEvent.created_at,
            orm.RunEvent.payload_json,
        )
        .where(orm.RunEvent.run_id == run_id, orm.RunEvent.event_type.in_(types))
        .order_by(orm.RunEvent.sequence)
    ).mappings().all()
    events = []
    for row in rows:
        payload = row["payload_json"] if isinstance(row["payload_json"], dict) else {}
        if payload.get("projected_from"):
            continue
        error = payload.get("error")
        code = None
        if isinstance(error, dict):
            code = error.get("code")
        elif isinstance(error, str):
            code = error
        if code is None and isinstance(payload.get("error_json"), dict):
            code = payload["error_json"].get("code")
        events.append({
            "sequence": row["sequence"],
            "event_type": row["event_type"],
            "created_at": row["created_at"],
            "call_id": payload.get("call_id"),
            "model_call_id": payload.get("model_call_id"),
            "error_code": code,
            "activity": payload.get("activity"),
            "decision": payload.get("decision"),
            "reason": payload.get("reason"),
            "reason_detail": payload.get("reason_detail"),
            "selected_model": payload.get("selected_model"),
            "error": error if isinstance(error, dict) else None,
        })
    return events


def _model_row(s: Any, run_id: str, call_id: str, events: list[dict[str, Any]]) -> dict[str, Any] | None:
    model_call_id = None
    for event in events:
        if event.get("call_id") == call_id and event.get("model_call_id"):
            model_call_id = event["model_call_id"]
    row = None
    if model_call_id:
        row = s.get(orm.ModelCall, model_call_id)
        if row is not None and row.run_id != run_id:
            row = None
    if row is None:
        row = s.scalars(
            select(orm.ModelCall).where(orm.ModelCall.id == call_id, orm.ModelCall.run_id == run_id)
        ).first()
    if row is None:
        return None
    return {
        "id": row.id,
        "run_id": row.run_id,
        "provider": row.provider,
        "model": row.model,
        "status": row.status,
        "prompt_tokens": row.prompt_tokens,
        "completion_tokens": row.completion_tokens,
        "latency_ms": row.latency_ms,
        "created_at": row.created_at,
        "request_json": row.request_json,
        "response_json": row.response_json,
        "error_json": row.error_json,
    }


def _dead_letters(s: Any, run_id: str) -> list[dict[str, Any]]:
    rows = s.execute(
        select(
            orm.DeadLetterJob.id,
            orm.DeadLetterJob.attempts,
            orm.DeadLetterJob.disposition,
            orm.DeadLetterJob.error_json,
        ).where(orm.DeadLetterJob.payload_json["run_id"].astext == run_id)
    ).mappings().all()
    found = []
    for row in rows:
        error = row["error_json"] if isinstance(row["error_json"], dict) else {}
        found.append({
            "id": row["id"],
            "attempts": row["attempts"],
            "disposition": row["disposition"],
            "code": error.get("code"),
        })
    return found


def _wait_exists(events: list[dict[str, Any]], run_id: str, number: str) -> bool:
    retries = [event for event in events if event["event_type"] == "run.retry_scheduled"]
    for index, event in enumerate(retries, start=1):
        activity = event.get("activity") if isinstance(event.get("activity"), dict) else {}
        span_id = activity.get("span_id") if isinstance(activity, dict) else None
        prefix = f"retry:{run_id}:"
        if isinstance(span_id, str) and span_id.startswith(prefix) and span_id[len(prefix):] == number:
            return True
        if str(index) == number and not (isinstance(span_id, str) and span_id.startswith(prefix)):
            return True
    return False


def _clip(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value if len(value) <= limit else value[:limit] + "…"


def _run_summary(run: orm.AgentRun) -> dict[str, Any]:
    raw_in = run.input_json if isinstance(run.input_json, dict) else {}
    raw_out = run.output_json if isinstance(run.output_json, dict) else {}
    return {
        "status": run.status,
        "runType": run.run_type,
        "ownerRunId": run.owner_run_id,
        "traceId": run.trace_id,
        "createdAt": run.created_at,
        "queuedAt": run.queued_at,
        "startedAt": run.started_at,
        "endedAt": run.ended_at,
        "error": None if run.status == "succeeded" else run.error_json,
        "inputSummary": {
            "taskId": raw_in.get("task_id"),
            "toolName": raw_in.get("tool_name") or raw_in.get("name"),
            "message": _clip(raw_in.get("message"), 200),
        },
        "outputSummary": _clip(raw_out.get("text"), 500),
    }


def _step_summary(step: orm.AgentStep) -> dict[str, Any]:
    return {
        "stepIndex": step.step_index,
        "stepType": step.step_type,
        "name": step.name,
        "status": step.status,
        "startedAt": step.started_at,
        "endedAt": step.ended_at,
        "error": step.error_json,
    }


def _tool_summary(row: orm.ToolCall) -> dict[str, Any]:
    return {
        "toolName": row.tool_name,
        "status": row.status,
        "latencyMs": row.latency_ms,
        "startedAt": row.started_at,
        "endedAt": row.ended_at,
        "args": row.args_json,
        "result": row.result_json,
        "error": row.error_json,
    }
