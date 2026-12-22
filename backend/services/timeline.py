"""把一家 run 的账本收成开发者瀑布图。

不读数据库，也不读时钟。`model_calls.id`（`mcall_…`）和事件里的 `call_id` 不是同一个值，
行是调用结束才插入的，所以模型条优先用 `model.started` 的时间，对不上时用
`created_at - latency_ms` 并标 `approx`。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

# 有错误码就标成 error，哪怕原始状态是 succeeded 或 retry。
# 没结束、也没有错误码，才是 running。其余未知状态保持 ok。
_ERROR_STATES = frozenset({"failed", "error", "timeout", "cancelled", "canceled", "dead"})
_CAPACITY_CODE = "NO_RUN_SEAT"

_RUN_TYPE_NAMES = {
    "chat": "对话",
    "report": "月报",
    "data": "查数",
    "tool": "工具",
    "po": "采购",
    "open": "开放任务",
    "contract": "合同",
    "brand": "品牌",
}

_STEP_TYPE_NAMES = {
    "model": "模型",
    "tool": "工具",
}

_SECRET_KEYS = frozenset({
    "api_key", "secret", "password", "authorization", "cookie",
    "access_token", "refresh_token", "token",
})

_STRING_LIMIT = 8_000
_BODY_LIMIT = 64 * 1024
_STEP_SLACK = timedelta(milliseconds=50)
_OWN_EVENT = ""

_ROUTE_EVENTS = frozenset({"model.route_selected", "model.route_fallback"})
_MODEL_DONE = frozenset({"model.completed", "model.failed"})


def rows_to_spans(family: dict[str, Any]) -> dict[str, Any]:
    """先序深度优先。兄弟按起点、再按 id。"""
    runs = list(family.get("runs") or [])
    run_ids = {str(run["id"]) for run in runs}
    events = [_event(item) for item in family.get("events") or []]
    events = [item for item in events if _is_own(item)]
    by_run: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_run.setdefault(str(event["run_id"]), []).append(event)
    for rows in by_run.values():
        rows.sort(key=lambda item: (item["sequence"], _at(item["created_at"])))

    steps = [_step(item) for item in family.get("steps") or []]
    steps_by_run: dict[str, list[dict[str, Any]]] = {}
    for step in steps:
        steps_by_run.setdefault(str(step["run_id"]), []).append(step)

    spans: list[dict[str, Any]] = []
    for run in runs:
        run_id = str(run["id"])
        own = by_run.get(run_id, [])
        spans.append(_run_span(run, run_ids, by_run))
        queue = _queue_span(run, own)
        if queue is not None:
            spans.append(queue)
        spans.extend(_step_spans(run_id, steps_by_run.get(run_id, [])))
        spans.extend(_wait_spans(run_id, own))

    step_spans = [span for span in spans if span["kind"] == "step"]
    spans.extend(_tool_spans(family.get("tool_calls") or [], events, step_spans))
    spans.extend(_model_spans(
        family.get("model_calls") or [],
        events,
        family.get("usage_records") or [],
        step_spans,
    ))
    ordered = _preorder(spans)
    root_id = str(family["root_run_id"])
    root = next((span for span in ordered if span["id"] == f"run:{root_id}"), None)
    errors = sum(1 for span in ordered if span["status"] == "error")
    return {
        "rootRunId": root_id,
        "requestedRunId": str(family["requested_run_id"]),
        "serverNow": _at(family["server_now"]),
        "truncated": bool(family.get("truncated")),
        "summary": {
            "runCount": len(runs),
            "spanCount": len(ordered),
            "errorCount": errors,
            "durationMs": None if root is None else root["durationMs"],
        },
        "spans": ordered,
    }


def describe_span(parts: dict[str, Any]) -> dict[str, Any]:
    """详情原料收成一个可序列化的对象，时间写成 ISO。"""
    kind = parts["kind"]
    if kind == "run":
        body = dict(parts["run"])
        body["deadLetters"] = parts.get("dead_letters") or []
    elif kind == "step":
        body = dict(parts["step"])
    elif kind == "tool":
        body = dict(parts["tool_call"])
    elif kind == "wait":
        body = _wait_detail(parts)
    else:
        body = _model_detail(parts)
    return _jsonable(body)


def _wait_detail(parts: dict[str, Any]) -> dict[str, Any]:
    number = str(parts.get("number") or "")
    retries = [event for event in parts.get("events") or [] if event["event_type"] == "run.retry_scheduled"]
    chosen = None
    for index, event in enumerate(retries, start=1):
        activity = event.get("activity") if isinstance(event.get("activity"), dict) else {}
        span_id = activity.get("span_id") if isinstance(activity, dict) else None
        suffix = None
        if isinstance(span_id, str) and ":retry:" not in span_id and span_id.startswith("retry:"):
            suffix = span_id.rsplit(":", 1)[-1]
        if suffix == number or (suffix is None and str(index) == number):
            chosen = event
            break
    recovery = None
    if chosen is not None:
        prior = [
            event for event in parts.get("events") or []
            if event["event_type"] == "recovery.decided" and event["sequence"] < chosen["sequence"]
        ]
        recovery = prior[-1] if prior else None
    return {"retry": chosen, "recovery": recovery}


def _model_detail(parts: dict[str, Any]) -> dict[str, Any]:
    call_id = parts.get("call_id")
    call = parts.get("model_call")
    events = parts.get("events") or []
    started = next((
        event for event in events
        if event["event_type"] == "model.started" and event.get("call_id") == call_id
    ), None)
    routes = []
    for event in events:
        if event["event_type"] not in _ROUTE_EVENTS:
            continue
        if event.get("call_id") == call_id:
            routes.append(event)
            continue
        if event.get("call_id") or started is None or event["sequence"] > started["sequence"]:
            continue
        nxt = _next_model_started(events, event["sequence"])
        if nxt is not None and nxt.get("call_id") == call_id:
            routes.append(event)
    usage = parts.get("usage") or []
    cost = usage[0].get("estimated_cost_cents") if len(usage) == 1 else None
    return {
        "callId": call_id,
        "model": None if call is None else call.get("model"),
        "provider": None if call is None else call.get("provider"),
        "prompt_tokens": None if call is None else call.get("prompt_tokens"),
        "completion_tokens": None if call is None else call.get("completion_tokens"),
        "latencyMs": None if call is None else call.get("latency_ms"),
        "request_json": {} if call is None else call.get("request_json") or {},
        "response_json": {} if call is None else call.get("response_json") or {},
        "error": None if call is None else call.get("error_json"),
        "costCents": cost,
        "routes": routes,
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def present_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """密钥按键名精确替换。超长字符串先截断，整包超过 64KB 再标 truncated。"""
    raw = json.dumps(detail, default=str, ensure_ascii=False).encode()
    cleaned = _redact(detail)
    packed = json.dumps(cleaned, default=str, ensure_ascii=False).encode()
    truncated = len(raw) > _BODY_LIMIT or len(packed) > _BODY_LIMIT
    if len(packed) > _BODY_LIMIT:
        cleaned = {"preview": packed[:4000].decode(errors="ignore")}
    return {"detail": cleaned, "truncated": truncated, "bytes": len(raw)}


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SECRET_KEYS:
                cleaned[key] = "<redacted>"
            else:
                cleaned[key] = _redact(item)
        return cleaned
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str) and len(value) > _STRING_LIMIT:
        return value[:_STRING_LIMIT] + "…"
    return value


def _run_span(
    run: dict[str, Any],
    run_ids: set[str],
    events_by_run: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    run_id = str(run["id"])
    owner = run.get("owner_run_id")
    parent = f"run:{owner}" if isinstance(owner, str) and owner in run_ids else None
    raw = str(run.get("status") or "")
    # 成功之后库里可能还留着排队时的错误码。终态已经是成功，不再拿它标失败。
    error_code = None if raw == "succeeded" else _text(run.get("error_code"))
    return _span(
        span_id=f"run:{run_id}",
        parent_id=parent,
        run_id=run_id,
        kind="run",
        name=_run_name(run, events_by_run),
        raw=raw,
        start=_at(run.get("created_at")),
        end=_at(run.get("ended_at")),
        error_code=error_code,
        has_detail=True,
    )


def _run_name(run: dict[str, Any], events_by_run: dict[str, list[dict[str, Any]]]) -> str:
    task_id = _text(run.get("task_id"))
    owner = _text(run.get("owner_run_id"))
    if task_id and owner:
        wanted = f"tool:{task_id}"
        best: dict[str, Any] | None = None
        for event in events_by_run.get(owner, []):
            activity = event.get("activity") or {}
            if activity.get("span_id") == wanted and (best is None or event["sequence"] >= best["sequence"]):
                best = event
        label = _text((best or {}).get("activity", {}).get("label") if best else None)
        if label:
            return label
    tool_name = _text(run.get("tool_name"))
    if tool_name:
        return tool_name
    run_type = str(run.get("run_type") or "")
    return _RUN_TYPE_NAMES.get(run_type, run_type or "run")


def _queue_span(run: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any] | None:
    start = _at(run.get("queued_at")) or _at(run.get("created_at"))
    started = [event for event in events if event["event_type"] == "run.started"]
    end = _at(started[0]["created_at"]) if started else _at(run.get("started_at"))
    if start is None or end is None or start >= end:
        return None
    return _span(
        span_id=f"queue:{run['id']}",
        parent_id=f"run:{run['id']}",
        run_id=str(run["id"]),
        kind="queue",
        name="排队",
        raw="queued",
        start=start,
        end=end,
        has_detail=False,
    )


def _step_spans(run_id: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(steps, key=lambda item: (int(item["step_index"]), str(item["id"])))
    counts: dict[str, int] = {}
    for step in ordered:
        counts[str(step["step_type"])] = counts.get(str(step["step_type"]), 0) + 1
    seen: dict[str, int] = {}
    spans: list[dict[str, Any]] = []
    for step in ordered:
        step_type = str(step["step_type"])
        seen[step_type] = seen.get(step_type, 0) + 1
        base = _STEP_TYPE_NAMES.get(step_type, step_type)
        name = f"{base} {seen[step_type]}" if counts[step_type] > 1 else base
        given = _text(step.get("name"))
        if given and given != step_type:
            name = f"{name} · {given}" if counts[step_type] > 1 else given
        spans.append(_span(
            span_id=f"step:{run_id}:{step['step_index']}",
            parent_id=f"run:{run_id}",
            run_id=run_id,
            kind="step",
            name=name,
            raw=str(step.get("status") or ""),
            start=_at(step.get("started_at")),
            end=_at(step.get("ended_at")),
            error_code=_text(step.get("error_code")),
            has_detail=True,
        ))
    return spans


def _wait_spans(run_id: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    retries = [event for event in events if event["event_type"] == "run.retry_scheduled"]
    starts = [event for event in events if event["event_type"] == "run.started"]
    spans: list[dict[str, Any]] = []
    for index, retry in enumerate(retries, start=1):
        later = [event for event in starts if event["sequence"] > retry["sequence"]]
        end = _at(later[0]["created_at"]) if later else None
        number = _retry_number(retry, index)
        label = _text((retry.get("activity") or {}).get("label")) or "等待重试"
        if _text(retry.get("kind")) == "capacity":
            label = "正在排队等待模型资源"
        spans.append(_span(
            span_id=f"wait:{run_id}:{number}",
            parent_id=f"run:{run_id}",
            run_id=run_id,
            kind="wait",
            name=label,
            raw="retry",
            start=_at(retry["created_at"]),
            end=end,
            error_code=_retry_error_code(events, retry),
            has_detail=True,
        ))
    return spans


def _tool_spans(
    rows: list[dict[str, Any]],
    events: list[dict[str, Any]],
    steps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    labels = _activity_labels(events, "tool:")
    spans: list[dict[str, Any]] = []
    for row in rows:
        run_id = str(row["run_id"])
        tool_id = str(row["id"])
        start = _at(row.get("started_at")) or _at(row.get("created_at"))
        end = _at(row.get("ended_at"))
        latency = int(row.get("latency_ms") or 0)
        if start is not None and end is not None:
            pass
        elif latency > 0 and start is not None and end is None:
            end = start + timedelta(milliseconds=latency)
        elif latency > 0 and end is not None and start is None:
            start = end - timedelta(milliseconds=latency)
        elif latency > 0 and start is None and end is None:
            start = _at(row.get("created_at"))
            if start is not None:
                end = start + timedelta(milliseconds=latency)
        spans.append(_placed(
            _span(
                span_id=f"tool:{tool_id}",
                parent_id=f"run:{run_id}",
                run_id=run_id,
                kind="tool",
                name=str(row.get("tool_name") or "tool"),
                label=labels.get(f"tool:{tool_id}"),
                raw=str(row.get("status") or ""),
                start=start,
                end=end,
                error_code=_text(row.get("error_code")),
                has_detail=True,
            ),
            steps,
        ))
    return spans


def _model_spans(
    rows: list[dict[str, Any]],
    events: list[dict[str, Any]],
    usage: list[dict[str, Any]],
    steps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_run: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_run.setdefault(str(event["run_id"]), []).append(event)
    rows_by_run: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        rows_by_run.setdefault(str(row["run_id"]), []).append(row)
    spans: list[dict[str, Any]] = []
    for run_id, own in by_run.items():
        linked, used = _link_models(own, rows_by_run.get(run_id, []))
        for call_id, started, row in linked:
            spans.append(_placed(_model_span(run_id, call_id, started, row, own, usage), steps))
        for row in rows_by_run.get(run_id, []):
            if str(row["id"]) in used:
                continue
            spans.append(_placed(_model_span(run_id, None, None, row, own, usage), steps))
    # 只有模型行、没有任何事件的 run 也要画出来。
    for run_id, run_rows in rows_by_run.items():
        if run_id in by_run:
            continue
        for row in run_rows:
            spans.append(_placed(_model_span(run_id, None, None, row, [], usage), steps))
    return spans


def _link_models(
    events: list[dict[str, Any]],
    rows: list[dict[str, Any]],
) -> tuple[list[tuple[str, dict[str, Any], dict[str, Any] | None]], set[str]]:
    """优先用完成事件上的 model_call_id。剩下的按时间顺序一对一。"""
    started: dict[str, dict[str, Any]] = {}
    for event in events:
        if event["event_type"] != "model.started":
            continue
        call_id = _text(event.get("call_id"))
        if call_id and call_id not in started:
            started[call_id] = event
    done_by_call = {}
    for event in events:
        if event["event_type"] not in _MODEL_DONE:
            continue
        call_id = _text(event.get("call_id"))
        if call_id:
            done_by_call[call_id] = event
    by_id = {str(row["id"]): row for row in rows}
    used: set[str] = set()
    linked: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
    pending: list[tuple[str, dict[str, Any]]] = []
    for call_id, event in started.items():
        done = done_by_call.get(call_id)
        model_call_id = _text(done.get("model_call_id")) if done else None
        row = by_id.get(model_call_id or "")
        if row is not None:
            used.add(str(row["id"]))
            linked.append((call_id, event, row))
        else:
            pending.append((call_id, event))
    leftover = [row for row in rows if str(row["id"]) not in used]
    leftover.sort(key=lambda row: (_at(row.get("created_at")) or datetime.min.replace(tzinfo=UTC), str(row["id"])))
    pending.sort(key=lambda item: (_at(item[1]["created_at"]), item[1]["sequence"]))
    for (call_id, event), row in zip(pending, leftover, strict=False):
        used.add(str(row["id"]))
        linked.append((call_id, event, row))
    for call_id, event in pending[len(leftover):]:
        linked.append((call_id, event, None))
    return linked, used


def _model_span(
    run_id: str,
    call_id: str | None,
    started: dict[str, Any] | None,
    row: dict[str, Any] | None,
    events: list[dict[str, Any]],
    usage: list[dict[str, Any]],
) -> dict[str, Any]:
    latency = int((row or {}).get("latency_ms") or 0)
    approx = False
    if started is not None:
        start = _at(started["created_at"])
    elif row is not None and _at(row.get("created_at")) is not None:
        # 行在调用结束后插入，起点要倒推。
        start = _at(row["created_at"]) - timedelta(milliseconds=latency)
        approx = True
    else:
        start = None
    end = None if start is None else start + timedelta(milliseconds=latency)
    if row is None and started is not None:
        done = _done_event(events, call_id)
        if done is not None:
            end = _at(done["created_at"])
    raw = str((row or {}).get("status") or "")
    if not raw and started is not None:
        raw = "running" if end is None else "succeeded"
    span_id = f"model:{call_id}" if call_id else f"model:{(row or {}).get('id')}"
    attrs: dict[str, Any] = {}
    if row is not None:
        attrs["model"] = row.get("model")
        attrs["provider"] = row.get("provider")
        attrs["prompt_tokens"] = row.get("prompt_tokens")
        attrs["completion_tokens"] = row.get("completion_tokens")
        cost = _cost(usage, row)
        if cost is not None:
            attrs["costCents"] = cost
    route = _route_for(events, call_id, started)
    if route is not None:
        attrs["routeDecision"] = route.get("decision")
        attrs["routeReason"] = route.get("reason")
        attrs["routeModel"] = route.get("selected_model")
    label = None
    if started is not None:
        label = _text((started.get("activity") or {}).get("label"))
    return _span(
        span_id=span_id,
        parent_id=f"run:{run_id}",
        run_id=run_id,
        kind="model",
        name=str((row or {}).get("model") or label or "模型"),
        label=label,
        raw=raw,
        start=start,
        end=end,
        error_code=_text((row or {}).get("error_code")),
        attrs=attrs,
        approx=approx,
        has_detail=True,
    )


def _route_for(
    events: list[dict[str, Any]],
    call_id: str | None,
    started: dict[str, Any] | None,
) -> dict[str, Any] | None:
    matched: dict[str, Any] | None = None
    if call_id:
        for event in events:
            if event["event_type"] in _ROUTE_EVENTS and _text(event.get("call_id")) == call_id:
                matched = event
    if matched is None and started is not None:
        for event in events:
            if event["event_type"] not in _ROUTE_EVENTS or _text(event.get("call_id")):
                continue
            if event["sequence"] > started["sequence"]:
                continue
            nxt = _next_model_started(events, event["sequence"])
            if nxt is not None and _text(nxt.get("call_id")) == call_id:
                matched = event
    if matched is None:
        return None
    return matched


def _next_model_started(events: list[dict[str, Any]], sequence: int) -> dict[str, Any] | None:
    for event in events:
        if event["event_type"] == "model.started" and event["sequence"] > sequence and _text(event.get("call_id")):
            return event
    return None


def _done_event(events: list[dict[str, Any]], call_id: str | None) -> dict[str, Any] | None:
    if not call_id:
        return None
    for event in events:
        if event["event_type"] in _MODEL_DONE and _text(event.get("call_id")) == call_id:
            return event
    return None


def _cost(usage: list[dict[str, Any]], row: dict[str, Any]) -> int | None:
    created = _at(row.get("created_at"))
    matches = [
        item for item in usage
        if str(item.get("run_id")) == str(row.get("run_id"))
        and _at(item.get("created_at")) == created
        and item.get("model") == row.get("model")
    ]
    if len(matches) != 1:
        return None
    return int(matches[0].get("estimated_cost_cents") or 0)


def _placed(span: dict[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    start = span["startedAt"]
    if not isinstance(start, datetime):
        return span
    hits = []
    for step in steps:
        if step["runId"] != span["runId"] or not isinstance(step["startedAt"], datetime):
            continue
        opened = step["startedAt"] - _STEP_SLACK
        closed = step["endedAt"]
        if start >= opened and (closed is None or start <= closed + _STEP_SLACK):
            hits.append(step)
    if hits:
        chosen = max(hits, key=lambda step: step["startedAt"])
        span["parentId"] = chosen["id"]
    return span


def _activity_labels(events: list[dict[str, Any]], prefix: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for event in events:
        activity = event.get("activity") or {}
        span_id = _text(activity.get("span_id"))
        label = _text(activity.get("label"))
        if span_id and label and span_id.startswith(prefix):
            found[span_id] = label
    return found


def _retry_error_code(events: list[dict[str, Any]], retry: dict[str, Any]) -> str | None:
    """重试条自己的错误码优先。没有时用它前面的恢复决定。没座位的旧事件只有 kind。"""
    own = _text(retry.get("error_code"))
    if own:
        return own
    prior = _recovery_code(events, int(retry["sequence"]))
    if prior:
        return prior
    if _text(retry.get("kind")) == "capacity":
        return _CAPACITY_CODE
    return None


def _recovery_code(events: list[dict[str, Any]], sequence: int) -> str | None:
    prior = [
        event for event in events
        if event["event_type"] == "recovery.decided" and event["sequence"] < sequence
    ]
    if not prior:
        return None
    return _text(prior[-1].get("error_code"))


def _retry_number(event: dict[str, Any], ordinal: int) -> str:
    span_id = _text((event.get("activity") or {}).get("span_id"))
    prefix = f"retry:{event['run_id']}:"
    if span_id and span_id.startswith(prefix) and span_id[len(prefix):].isdigit():
        return span_id[len(prefix):]
    return str(ordinal)


def _preorder(spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = {span["id"] for span in spans}
    by_parent: dict[str | None, list[dict[str, Any]]] = {}
    for span in spans:
        parent = span["parentId"] if span["parentId"] in ids else None
        span["parentId"] = parent
        by_parent.setdefault(parent, []).append(span)
    for children in by_parent.values():
        children.sort(key=lambda span: (_sort_time(span["startedAt"]), span["id"]))
    ordered: list[dict[str, Any]] = []

    def walk(span: dict[str, Any], depth: int) -> None:
        span["depth"] = depth
        ordered.append(span)
        for child in by_parent.get(span["id"], []):
            walk(child, depth + 1)

    for root in by_parent.get(None, []):
        walk(root, 0)
    return ordered


def _span(
    *,
    span_id: str,
    parent_id: str | None,
    run_id: str,
    kind: str,
    name: str,
    raw: str,
    start: datetime | None,
    end: datetime | None,
    label: str | None = None,
    error_code: str | None = None,
    attrs: dict[str, Any] | None = None,
    approx: bool = False,
    has_detail: bool = False,
) -> dict[str, Any]:
    # 没有起点时不要读本机时钟。调用方已经尽量从事件或行上取过时间。
    if start is None:
        start = datetime(1970, 1, 1, tzinfo=UTC)
        approx = True
    # 错误码优先于 retry 这类原始状态。succeeded 的错误码在组装 run span 时已经丢掉。
    if error_code or (end is not None and _is_error(raw)):
        status = "error"
    elif end is None:
        status = "running"
    else:
        status = "ok"
    return {
        "id": span_id,
        "parentId": parent_id,
        "depth": 0,
        "runId": run_id,
        "kind": kind,
        "name": name,
        "label": label,
        "status": status,
        "rawStatus": raw,
        "startedAt": start,
        "endedAt": end,
        "durationMs": None if end is None else max(0, int((end - start).total_seconds() * 1000)),
        "approx": approx,
        "errorCode": error_code,
        "attrs": attrs or {},
        "hasDetail": has_detail,
    }


def _is_error(raw: str) -> bool:
    token = raw.strip().lower()
    return token in _ERROR_STATES or token.startswith("dead")


def _is_own(event: dict[str, Any]) -> bool:
    projected = _text(event.get("projected_from"))
    return projected is None or projected == _OWN_EVENT or projected == str(event.get("run_id"))


def _event(item: dict[str, Any]) -> dict[str, Any]:
    activity = item.get("activity")
    if not isinstance(activity, dict):
        activity = None
    return {
        "run_id": item.get("run_id"),
        "sequence": int(item.get("sequence") or 0),
        "event_type": str(item.get("event_type") or ""),
        "created_at": _at(item.get("created_at")),
        "activity": activity,
        "call_id": _text(item.get("call_id")),
        "model_call_id": _text(item.get("model_call_id")),
        "projected_from": item.get("projected_from"),
        "error_code": _text(item.get("error_code")),
        "kind": _text(item.get("kind")),
        "decision": item.get("decision"),
        "reason": item.get("reason"),
        "reason_detail": item.get("reason_detail"),
        "selected_model": item.get("selected_model"),
        "selected_provider": item.get("selected_provider"),
        "route_task": item.get("route_task"),
        "fallback_from": item.get("fallback_from"),
    }


def _step(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "run_id": item.get("run_id"),
        "step_index": int(item.get("step_index") or 0),
        "step_type": item.get("step_type") or "",
        "name": item.get("name") or "",
        "status": item.get("status") or "",
        "started_at": item.get("started_at"),
        "ended_at": item.get("ended_at"),
        "error_code": item.get("error_code"),
    }


def _sort_time(value: datetime | None) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return datetime.min.replace(tzinfo=UTC)


def _at(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None
