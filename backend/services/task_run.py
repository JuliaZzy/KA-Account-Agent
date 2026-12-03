"""一项计划对应一个子 run，处理器执行工具，父任务汇总回答。"""

from __future__ import annotations

import asyncio
import base64
import logging
from dataclasses import replace
from typing import Any

from ..db import Database
from ..llm.context import bind_call_context
from ..orchestrator.gather import checkpoint_state, finish_child, load_state
from ..orchestrator.plan import PlanTask, tool_name_for
from ..repositories.run_repository import latest_checkpoint
from ..resilience import classify, to_error_json
from ..resilience.decision import RecoveryContext, decide
from ..run_policy import RunStopped
from ..services.run_names import StepStatus, StepType, ToolCallStatus, step_name, tool_error
from ..services.session_tools import tools as turn_tools
from .run_execution import check_run_control
from .tool_execution import execute_tool

log = logging.getLogger(__name__)


async def execute_task(db: Database, llm: Any, run: dict[str, Any]) -> dict[str, Any]:
    """在子任务中执行计划工具，结果写波次记录，用户对话由父任务生成。"""
    payload = run.get("input_json") if isinstance(run.get("input_json"), dict) else {}
    session_id = str(payload.get("session_id") or "")
    session = db.session(session_id)
    if not session:
        result = _failed(payload, "chat run has no session")
        await asyncio.to_thread(finish_child, db, run, result)
        return result
    text = str(payload.get("message") or "")
    images = [url for url in (payload.get("images") or []) if isinstance(url, str)]
    documents = _documents(payload.get("documents") or [])
    registry = turn_tools(db, llm, session, text, images=images, documents=documents)
    name = str(payload.get("tool_name") or "")
    if not name:
        task = PlanTask(
            id=str(payload.get("task_id") or ""),
            kind=str(payload.get("kind") or "tool"),
            name=str(payload.get("name") or ""),
            input=payload.get("input") if isinstance(payload.get("input"), dict) else {},
        )
        name = tool_name_for(task)
    saved = _saved_result(db, run, payload, name)
    if saved is not None:
        return await _settle(db, run, saved)
    if name == "report.draft":
        from ..orchestrator.report import execute_report

        # 报告自行记录阶段和父结果，但调用仍经过同一个超时与错误边界。
        async def report_handler(_args, context):
            return await execute_report(db, llm, run, session)

        report_tool = replace(registry.get(name), fn=report_handler)
        return await execute_tool(report_tool, {}, {}, required=True)
    tool = registry.find(name)
    parameters = tool.parameters if tool is not None else None
    args = _arguments_for(payload, list(session.get("history") or []), parameters)
    step = db.insert_step(run["id"], StepType.TOOL, step_name(StepType.TOOL, name), args)
    step_id = None if step is None else step["id"]
    if tool is None:
        result = _failed(payload, f"unknown tool {name}", name=name)
        if step_id:
            db.finish_step(step_id, StepStatus.FAILED, None, {"message": result["error"]})
        return await _settle(db, run, result)

    # 执行副作用前先认领幂等记录，让租约恢复能区分调用前崩溃与外部结果不确定。
    claimed_id: str | None = None
    if tool.side_effect and tool.idempotency_required and step_id:
        key = _planned_idempotency_key(name, run, payload, step_id)
        claimed = db.claim_tool_call(
            run["id"], step_id, tool_name=name, args=args, idempotency_key=key,
        )
        if claimed is None:
            result = _failed(payload, "tool run is no longer active", name=name)
            db.finish_step(step_id, StepStatus.FAILED, None, {"message": result["error"]})
            await asyncio.to_thread(finish_child, db, run, result)
            return result
        row, created = claimed
        if not created:
            result = _reused_planned_call(db, step_id, payload, name, row)
            return await _settle(db, run, result)
        claimed_id = str(row["id"])

    try:
        check_run_control(db.find_agent_run_by_id(str(run["id"])) or {"status": "cancelled"})
        with bind_call_context(db=db, run_id=str(run["id"]), step_id=step_id, purpose=name):
            raw = await execute_tool(tool, args, {
                "run_id": run["id"], "step_id": step_id,
                "history": session.get("history") or [],
            })
        if not isinstance(raw, dict):
            raw = {"ok": True, "data": raw}
        ok = raw.get("ok", True) is not False and not raw.get("error")
        result = {
            "id": payload.get("task_id"),
            "kind": payload.get("kind"),
            "name": name,
            "ok": bool(ok),
            "error": None if ok else str(raw.get("error") or "tool failed"),
            "payload": raw,
        }
        if claimed_id:
            _complete_planned_call(db, claimed_id, result, raw)
        else:
            _record_tool(db, run, step_id, name, args, result, raw)
    except RunStopped:
        raise
    except Exception as exc:
        kind = classify(exc)
        failure = to_error_json(exc)
        decision = decide(failure, RecoveryContext(layer="tool", side_effect=tool.side_effect,
                                                   uncertain=tool.side_effect))
        db.record_recovery_action(str(run["id"]), failure, decision.record(remaining=0))
        result = _failed(payload, failure["message"], name=name)
        result["payload"] = {"error_json": failure}
        if claimed_id:
            _complete_planned_call(db, claimed_id, result, result["payload"])
        else:
            _record_tool(db, run, step_id, name, args, result, result["payload"])
        if not tool.side_effect or kind.name == "budget":
            raise
        log.exception("child tool %s failed", name)
    return await _settle(db, run, result)


def _tool_checkpoint(result: dict[str, Any]) -> dict[str, Any] | None:
    if not result.get("ok"):
        return None
    return checkpoint_state([], [], {}, extra={"phase": "tool_done", "result": result})


async def _settle(db: Database, run: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """工具记录已持久化 checkpoint，在事件循环外唤醒父任务。"""
    await asyncio.to_thread(finish_child, db, run, result)
    return result


def _saved_result(
    db: Database, run: dict[str, Any], payload: dict[str, Any], name: str,
) -> dict[str, Any] | None:
    state = load_state(latest_checkpoint(db, run["id"]))
    if isinstance(state, dict) and state.get("phase") == "tool_done" and isinstance(state.get("result"), dict):
        return state["result"]
    org_id = str(run.get("org_id") or "")
    if not org_id:
        return None
    trace = db.run_trace(org_id, run["id"]) or {}
    for call in reversed(trace.get("tool_calls") or []):
        if call.get("tool_name") != name or call.get("status") != ToolCallStatus.SUCCEEDED:
            continue
        raw = call.get("result_json") if isinstance(call.get("result_json"), dict) else {}
        return {
            "id": payload.get("task_id"),
            "kind": payload.get("kind"),
            "name": name,
            "ok": True,
            "error": None,
            "payload": raw,
        }
    return None


def _planned_idempotency_key(
    name: str, run: dict[str, Any], payload: dict[str, Any], step_id: str,
) -> str:
    """计划副作用的幂等键由调度者与任务标识共同确定。"""
    task_id = str(payload.get("task_id") or step_id)
    owner_id = str(run.get("owner_run_id") or payload.get("owner_run_id") or run["id"])
    return f"{name}:{owner_id}:{task_id}"


def _reused_planned_call(
    db: Database,
    step_id: str,
    payload: dict[str, Any],
    name: str,
    row: dict[str, Any],
) -> dict[str, Any]:
    """恢复时复用持久化的副作用结果，不能再次调用处理器。"""
    status = str(row.get("status") or ToolCallStatus.FAILED)
    if status == ToolCallStatus.RUNNING:
        error = tool_error(
            "TOOL_RESPONSE_LOST", "side-effect result was lost; manual review is required",
        )
        db.complete_tool_call(
            row["id"], result={}, status=ToolCallStatus.RESPONSE_LOST, latency_ms=0,
            error=error, audit=True, manual_review=True,
            step_status=StepStatus.FAILED, step_output={}, step_error=error,
        )
        result = _failed(payload, error["message"], name=name)
        result["payload"] = {"error_json": error}
        db.finish_step(step_id, StepStatus.FAILED, {}, error)
        return result

    if status == ToolCallStatus.SUCCEEDED:
        raw = row.get("result_json") if isinstance(row.get("result_json"), dict) else {}
        ok = raw.get("ok", True) is not False and not raw.get("error")
        result = {
            "id": payload.get("task_id"), "kind": payload.get("kind"), "name": name,
            "ok": bool(ok), "error": None if ok else str(raw.get("error") or "tool failed"),
            "payload": raw,
        }
        db.finish_step(
            step_id, StepStatus.SUCCEEDED if ok else StepStatus.FAILED, raw,
            _stored_tool_error(result),
            _tool_checkpoint(result),
        )
        return result

    stored_error = row.get("error_json") if isinstance(row.get("error_json"), dict) else {}
    message = str(stored_error.get("message") or "tool failed")
    result = _failed(payload, message, name=name)
    result["payload"] = {"error_json": stored_error or {"message": message}}
    db.finish_step(step_id, StepStatus.FAILED, {}, stored_error or {"message": message})
    return result


def _stored_tool_error(result: dict[str, Any]) -> dict[str, Any] | None:
    if result.get("ok"):
        return None
    error: dict[str, Any] = {"message": result.get("error") or "tool failed"}
    payload = result.get("payload")
    if isinstance(payload, dict) and isinstance(payload.get("error_json"), dict):
        return dict(payload["error_json"])
    if isinstance(payload, dict) and payload.get("code"):
        error["code"] = str(payload["code"])
    return error


def _complete_planned_call(
    db: Database,
    tool_call_id: str,
    result: dict[str, Any],
    output: dict[str, Any] | None,
) -> None:
    """在同一事务结束已认领的副作用与当前步骤。"""
    ok = bool(result.get("ok"))
    status = ToolCallStatus.SUCCEEDED if ok else ToolCallStatus.FAILED
    error = _stored_tool_error(result)
    manual_review = bool(error and error.get("manual_review"))
    if manual_review:
        status = ToolCallStatus.RESPONSE_LOST
    db.complete_tool_call(
        tool_call_id,
        result=output or {},
        status=status,
        latency_ms=0,
        error=error,
        audit=True, manual_review=manual_review,
        step_status=StepStatus.SUCCEEDED if ok else StepStatus.FAILED,
        step_output=output if ok else {},
        step_error=error,
        checkpoint=_tool_checkpoint(result),
    )


def _record_tool(
    db: Database, run: dict[str, Any], step_id: str | None, name: str,
    args: dict[str, Any], result: dict[str, Any], output: dict[str, Any] | None,
) -> None:
    """工具记录和步骤一起落库，不能只保留 Redis 缓存。"""
    if not step_id:
        return
    ok = bool(result.get("ok"))
    status = StepStatus.SUCCEEDED if ok else StepStatus.FAILED
    error = _stored_tool_error(result)
    payload = run.get("input_json") if isinstance(run.get("input_json"), dict) else {}
    saved = db.insert_tool_call(
        run["id"], step_id,
        tool_name=name, args=args, result=output or {},
        status=ToolCallStatus.SUCCEEDED if ok else ToolCallStatus.FAILED,
        idempotency_key=f"{name}:{run['id']}:{payload.get('task_id') or step_id}",
        latency_ms=0, error=error,
        step_status=status, step_output=output, step_error=error,
        checkpoint=_tool_checkpoint(result),
    )
    if saved is None:
        db.finish_step(step_id, status, output, error)


def _documents(items: Any) -> list[tuple[str, bytes]]:
    documents: list[tuple[str, bytes]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        raw = item.get("data")
        if not name or not isinstance(raw, str):
            continue
        documents.append((name, base64.b64decode(raw)))
    return documents


def _arguments_for(
    payload: dict[str, Any],
    history: list[dict[str, Any]] | None = None,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按工具 schema 补参数。只写入 properties 里声明过的键。

    用户原话以前会无条件放进 message。socialcrawl_find 只接受 task、platform、limit，
    多出来的 message 会被整次拒绝。
    """
    args = dict(payload.get("input") or {}) if isinstance(payload.get("input"), dict) else {}
    prior = [item for item in (payload.get("prior") or []) if isinstance(item, dict)]
    name = str(payload.get("name") or payload.get("tool_name") or "")
    if name == "translate":
        text = _upstream_text(prior)
        if text and not str(args.get("text") or "").strip():
            args["text"] = text
    elif name == "send_email":
        translated = _upstream_translation(prior)
        if translated and not str(args.get("body") or "").strip():
            args["body"] = translated
    elif name == "web_search":
        args["query"] = _web_query(args, str(payload.get("message") or ""), history or [])
    if _schema_has(parameters, "message") and "message" not in args and payload.get("message"):
        asked = args.get("question") or args.get("text")
        if not asked:
            args["message"] = payload.get("message")
    return args


def _schema_has(parameters: dict[str, Any] | None, key: str) -> bool:
    if not isinstance(parameters, dict):
        return False
    props = parameters.get("properties")
    return isinstance(props, dict) and key in props


_TOPIC_FILLER = (
    "web_search", "搜索一下", "搜一下", "查一下", "检索",
    "可以", "好的", "好啊", "帮我", "请你", "请", "继续", "直接", "一下", "吧", "了", "用",
)


def _names_a_topic(text: str) -> bool:
    """只表达同意搜索而没有明确主题时返回 False。"""
    left = text.casefold()
    for token in _TOPIC_FILLER:
        left = left.replace(token, "")
    kept = "".join(ch for ch in left if not ch.isspace() and ch not in "，。！？、,.!：:")
    return len(kept) >= 2


def _web_query(args: dict[str, Any], current: str, history: list[dict[str, Any]]) -> str:
    """计划器的查询有明确主题时使用它，否则从上一轮补齐主题。"""
    query = " ".join(str(args.get("query") or "").split())
    spoken = " ".join(current.split())
    if query and _names_a_topic(query):
        return query[:500]
    if _names_a_topic(spoken):
        return spoken[:500]
    for message in reversed(history):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = " ".join(str(message.get("content") or "").split())
        if content in {"(message)", "(confirm)", "(image)"}:
            continue
        if content and _names_a_topic(content):
            return content[:500]
    return (query or spoken)[:500]


def _inner(result: dict[str, Any]) -> dict[str, Any]:
    payload = result.get("payload")
    return payload if isinstance(payload, dict) else {}


def _upstream_translation(prior: list[dict[str, Any]]) -> str:
    for result in reversed(prior):
        if result.get("name") != "translate" or not result.get("ok"):
            continue
        data = _inner(result).get("data")
        if isinstance(data, dict) and data.get("text"):
            return str(data["text"])
        if _inner(result).get("text"):
            return str(_inner(result)["text"])
    return ""


def _upstream_text(prior: list[dict[str, Any]]) -> str:
    translated = _upstream_translation(prior)
    if translated:
        return translated
    parts: list[str] = []
    for result in prior:
        if not result.get("ok"):
            continue
        inner = _inner(result)
        data = inner.get("data")
        if isinstance(data, dict) and data.get("text"):
            parts.append(str(data["text"]))
        elif inner.get("text"):
            parts.append(str(inner["text"]))
        elif isinstance(data, str):
            parts.append(data)
    return "\n\n".join(parts)


def _failed(payload: dict[str, Any], error: str, *, name: str | None = None) -> dict[str, Any]:
    return {
        "id": payload.get("task_id"),
        "kind": payload.get("kind"),
        "name": name or payload.get("tool_name") or payload.get("name"),
        "ok": False,
        "error": error,
        "payload": {},
    }
