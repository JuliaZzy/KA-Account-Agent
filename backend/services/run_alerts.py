"""列表上要露出来的失败。

对话 run 写成 succeeded 只说明回复写完了。工具失败、MCP 失败、step 失败、
模型调用失败都记成 warning，挂在子 run 和它的 owner 上。模型调用后来修好、
子 run 仍然成功，这次失败也留在告警里。run 自己的 error_json 是 error。
这里不改 run 状态。
"""

from __future__ import annotations

from typing import Any

_MESSAGE_LIMIT = 300

# 抄到父 run 的失败事件。旧数据的 payload 里没有 error，读 trace 时从 step 补上。
FAILED_EVENT_TYPES = frozenset({
    "step.failed",
    "model.failed",
    "tool.failed",
    "run.failed",
})


def attach_run_alerts(
    runs: list[dict[str, Any]],
    calls: list[dict[str, Any]],
    steps: list[dict[str, Any]] | None = None,
    model_calls: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """给每条 run 填上 alerts：自己的 error、名下的工具失败、step 失败、模型调用失败。"""
    listed = {str(run.get("id") or "") for run in runs}
    grouped: dict[str, list[dict[str, Any]]] = {run_id: [] for run_id in listed}
    for run in runs:
        alert = _run_error_alert(run)
        if alert is not None:
            grouped[str(run["id"])].append(alert)
    for call in calls:
        _keep(grouped, _tool_alert(call), str(call.get("run_id") or ""), str(call.get("owner_run_id") or ""))
    for step in steps or []:
        _keep(grouped, _step_alert(step), str(step.get("run_id") or ""), str(step.get("owner_run_id") or ""))
    for call in model_calls or []:
        _keep(grouped, _model_alert(call), str(call.get("run_id") or ""), str(call.get("owner_run_id") or ""))
    return [{**run, "alerts": _dedupe(grouped[str(run.get("id") or "")])} for run in runs]


def annotate_failed_events(events: list[dict[str, Any]], errors: dict[str, Any]) -> list[dict[str, Any]]:
    """失败事件的 payload 里没有 error 时，把 step 上的 error_json 抄进去。不改库。"""
    if not errors:
        return events
    annotated: list[dict[str, Any]] = []
    for event in events:
        payload = event.get("payload_json") if isinstance(event.get("payload_json"), dict) else None
        step_id = payload.get("step_id") if payload else None
        error = errors.get(step_id) if isinstance(step_id, str) else None
        if (
            event.get("event_type") not in FAILED_EVENT_TYPES
            or error is None
            or payload is None
            or payload.get("error")
            or payload.get("message")
        ):
            annotated.append(event)
            continue
        annotated.append({**event, "payload_json": {**payload, "error": error}})
    return annotated


def _keep(
    grouped: dict[str, list[dict[str, Any]]],
    alert: dict[str, Any] | None,
    run_id: str,
    owner_id: str,
) -> None:
    if alert is None:
        return
    if run_id in grouped:
        grouped[run_id].append(alert)
    if owner_id in grouped and owner_id != run_id:
        grouped[owner_id].append(dict(alert))


def _run_error_alert(run: dict[str, Any]) -> dict[str, Any] | None:
    # 成功收口前留下的排队错误不是这次的结果。
    if str(run.get("status") or "") == "succeeded":
        return None
    error = run.get("error_json") if isinstance(run.get("error_json"), dict) else {}
    code = str(error.get("code") or "").strip()
    message = str(error.get("message") or "").strip()
    if not code and not message:
        return None
    return {
        "code": code or "RUN_FAILED",
        "message": (message or code)[:_MESSAGE_LIMIT],
        "tool_name": None,
        "run_id": str(run.get("id") or ""),
        "step_id": None,
        "level": "error",
    }


def _tool_alert(call: dict[str, Any]) -> dict[str, Any] | None:
    """工具或 MCP 调用失败。子 run 仍可以是 succeeded。"""
    error = call.get("error_json") if isinstance(call.get("error_json"), dict) else {}
    result = call.get("result_json") if isinstance(call.get("result_json"), dict) else {}
    code = str(error.get("code") or "").strip()
    message = str(error.get("message") or "").strip()
    status = str(call.get("status") or "")
    if status == "failed" or code or message:
        return _alert(code or "TOOL_FAILED", message or "tool failed", call)
    text = _result_text(result)
    if result.get("ok") is False or text.lower().startswith("mcp error"):
        validation = "32602" in text or "invalid arguments" in text.lower() or "validation" in text.lower()
        return _alert(
            "TOOL_VALIDATION_ERROR" if validation else "TOOL_UPSTREAM_ERROR",
            text or str(result.get("error") or "tool failed"),
            call,
        )
    return None


def _step_alert(step: dict[str, Any]) -> dict[str, Any] | None:
    """step.status 是 failed。原因用库里的 error_json，不另写一句。"""
    if str(step.get("status") or "") != "failed":
        return None
    error = step.get("error_json") if isinstance(step.get("error_json"), dict) else {}
    code = str(error.get("code") or "").strip()
    message = str(error.get("message") or "").strip()
    if not code and not message and error:
        message = str(error)
    shown = message or code or "STEP_FAILED"
    return {
        "code": (code or shown)[:_MESSAGE_LIMIT],
        "message": shown[:_MESSAGE_LIMIT],
        "tool_name": _step_name(step),
        "run_id": str(step.get("run_id") or ""),
        "step_id": str(step.get("id") or "") or None,
        "level": "warning",
    }


def _model_alert(call: dict[str, Any]) -> dict[str, Any] | None:
    """模型调用失败。后面修好了、step 和 run 仍是 succeeded，这次失败也要露出来。"""
    if str(call.get("status") or "") != "failed":
        return None
    error = call.get("error_json") if isinstance(call.get("error_json"), dict) else {}
    code = str(error.get("code") or "").strip()
    message = str(error.get("message") or error.get("cause") or "").strip()
    shown = message or code or "MODEL_FAILED"
    name = str(call.get("schema_name") or call.get("step_name") or call.get("model") or "").strip()
    step_id = call.get("step_id")
    return {
        "code": (code or shown)[:_MESSAGE_LIMIT],
        "message": shown[:_MESSAGE_LIMIT],
        "tool_name": name or None,
        "run_id": str(call.get("run_id") or ""),
        "step_id": step_id if isinstance(step_id, str) and step_id else None,
        "level": "warning",
    }


def _step_name(step: dict[str, Any]) -> str | None:
    raw = step.get("input_json") if isinstance(step.get("input_json"), dict) else {}
    purpose = str(raw.get("purpose") or "").strip()
    if purpose:
        return purpose
    name = step.get("name")
    return name if isinstance(name, str) and name else None


def _result_text(result: dict[str, Any]) -> str:
    data = result.get("data")
    if isinstance(data, dict):
        return str(data.get("text") or "").strip()
    if isinstance(data, str):
        return data.strip()
    return ""


def _alert(code: str, message: str, call: dict[str, Any]) -> dict[str, Any]:
    tool_name = call.get("tool_name")
    return {
        "code": code,
        "message": message[:_MESSAGE_LIMIT],
        "tool_name": tool_name if isinstance(tool_name, str) and tool_name else None,
        "run_id": str(call.get("run_id") or ""),
        "step_id": None,
        "level": "warning",
    }


def _dedupe(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str, str]] = set()
    kept: list[dict[str, Any]] = []
    for alert in alerts:
        key = (
            str(alert.get("code") or ""),
            str(alert.get("tool_name") or ""),
            str(alert.get("run_id") or ""),
            str(alert.get("step_id") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        kept.append(alert)
    return kept
