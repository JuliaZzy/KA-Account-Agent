"""Chat parent run: PLAN, dispatch waves, then ANSWER. Does not execute tools."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from typing import Any

from ..db import Database
from ..llm import calls as model_calls
from ..memory import attach, prompt_context, prompt_turns, standing_block, summary_block
from ..repositories.run_repository import (
    append_checkpoint,
    find_runs_by_owner,
    latest_checkpoint,
    note_running_reply,
)
from ..services.run_names import StepStatus, StepType, step_name
from ..text2sql.text2sql import prompt_view
from .auth_gate import authorize
from .gather import checkpoint_state, collect_wave, dispatch_wave, load_state, recovered_plan
from .plan import (
    PLAN_FAILURE_MESSAGE,
    PLAN_UNUSABLE_NOTE,
    InvalidPlan,
    company_mentions_from,
    declined_from,
    declined_result,
    make_plan,
    parse_tasks,
    reject_plan,
)
from .prompt import build_answer_prompt
from .reply_pace import ReplyPace


def _blocked_message(state: dict[str, Any] | None) -> str | None:
    if not isinstance(state, dict) or state.get("phase") != "auth_blocked":
        return None
    message = state.get("auth_message")
    if isinstance(message, str) and message.strip():
        return message
    return None


def _needs_gate(state: dict[str, Any] | None, *, unusable: bool, already_ran: bool) -> bool:
    """计划已经派发过，或这份 checkpoint 已经记过鉴权，就不再判一次。"""
    if unusable or already_ran:
        return False
    if not isinstance(state, dict):
        return True
    if state.get("phase") in {"auth_allowed", "auth_blocked", "answer_done"}:
        return False
    return not state.get("wave_id")


def _declined_from_plan_step(db: Database, run: dict[str, Any]) -> dict[str, str] | None:
    org_id = str(run.get("org_id") or "")
    if not org_id:
        return None
    trace = db.run_trace(org_id, run["id"]) or {}
    for step in trace.get("steps") or []:
        step_input = step.get("input_json") if isinstance(step.get("input_json"), dict) else {}
        if step_input.get("purpose") != "orchestrator.plan" or step.get("status") != StepStatus.SUCCEEDED:
            continue
        output = step.get("output_json") if isinstance(step.get("output_json"), dict) else {}
        return declined_from(output)
    return None


def _mentions_from_plan_step(db: Database, run: dict[str, Any]) -> list[str]:
    org_id = str(run.get("org_id") or "")
    if not org_id:
        return []
    trace = db.run_trace(org_id, run["id"]) or {}
    for step in trace.get("steps") or []:
        step_input = step.get("input_json") if isinstance(step.get("input_json"), dict) else {}
        if step_input.get("purpose") != "orchestrator.plan" or step.get("status") != StepStatus.SUCCEEDED:
            continue
        output = step.get("output_json") if isinstance(step.get("output_json"), dict) else {}
        return company_mentions_from(output)
    return []


def _record_auth(
    db: Database,
    run_id: str,
    tasks: list[Any],
    finished: list[str],
    results: dict[str, dict[str, Any]],
    decision: Any,
    plan_note: str | None,
    declined: dict[str, str] | None = None,
) -> None:
    extra: dict[str, Any] = {
        "phase": "auth_blocked" if decision.blocked else "auth_allowed",
        "auth_outcome": decision.outcome,
    }
    if decision.message:
        extra["auth_message"] = decision.message
    if plan_note:
        extra["plan_note"] = plan_note
    if declined:
        extra["declined"] = declined
    saved = append_checkpoint(db, run_id, checkpoint_state(tasks, finished, results, extra=extra))
    if saved is None:
        raise RuntimeError("auth checkpoint was not written")


async def execute_parent(db: Database, llm: Any, run: dict[str, Any], session: dict[str, Any]) -> dict[str, Any] | None:
    """Advance one parent claim. None means parked for a wave (do not complete)."""
    payload = run.get("input_json") if isinstance(run.get("input_json"), dict) else {}
    text = str(payload.get("message") or "")
    state = load_state(latest_checkpoint(db, run["id"]))
    saved = _saved_answer(state)
    if saved is None:
        saved = _answer_from_step(db, run)
    if saved is not None:
        return {"text": saved}
    blocked = _blocked_message(state)
    if blocked is not None:
        note_running_reply(db, run["id"], blocked)
        return {"text": blocked}

    plan_note: str | None = None
    mentions: list[str] = []
    declined: dict[str, str] | None = None
    unusable = False
    already_ran = False
    if state is None:
        recovered = recovered_plan(db, run)
        if recovered is None:
            noted = _unusable_plan(db, run)
            if noted is not None:
                tasks, finished, results, plan_note = [], [], {}, noted
                unusable = True
            else:
                draft = await make_plan(
                    llm, message=text,
                    attachments=[name for name in (payload.get("attachments") or []) if isinstance(name, str)],
                    history=list(session.get("history") or []),
                    folded_through=int(session.get("folded_through") or 0),
                    open_po=_open_po(session),
                    db=db, run_id=run["id"],
                    memory=_session_memory(db, session),
                    checkpoint=lambda planned, rejected, note, declined=None: checkpoint_state(
                        planned,
                        [str(item["id"]) for item in rejected if item.get("id")],
                        {str(item["id"]): item for item in rejected if item.get("id")},
                        extra={
                            "phase": "planned",
                            **({"plan_note": note} if note else {}),
                            **({"declined": declined} if declined else {}),
                        },
                    ),
                )
                tasks = draft.tasks
                finished = [str(item["id"]) for item in draft.rejected if item.get("id")]
                results = {str(item["id"]): item for item in draft.rejected if item.get("id")}
                plan_note = draft.note
                mentions = list(draft.company_mentions)
                declined = draft.declined
                unusable = draft.unusable
        else:
            tasks, finished, results = recovered
            mentions = _mentions_from_plan_step(db, run)
            declined = _declined_from_plan_step(db, run)
            already_ran = bool(find_runs_by_owner(db, str(run["id"])))
    else:
        tasks = parse_tasks({"tasks": state.get("tasks") or []})
        finished = [str(item) for item in (state.get("finished") or []) if item]
        results = dict(state.get("results") or {})
        stored = declined_from({"declined": state.get("declined")})
        declined = stored if stored and (not tasks or stored.get("reason") == "need_file") else None
        if isinstance(state.get("plan_note"), str):
            plan_note = state["plan_note"]
        if plan_note == PLAN_UNUSABLE_NOTE:
            unusable = True
        mentions = _mentions_from_plan_step(db, run)
        wave_id = state.get("wave_id")
        session_id = str(session["id"])
        if isinstance(wave_id, str) and wave_id:
            collected = await asyncio.to_thread(collect_wave, db, run, session_id, wave_id)
            for task_id, item in collected.items():
                results[task_id] = item
                if task_id not in finished:
                    finished.append(task_id)

    if _needs_gate(state, unusable=unusable, already_ran=already_ran):
        decision = authorize(db, session, text, mentions)
        _record_auth(db, run["id"], tasks, finished, results, decision, plan_note, declined)
        if decision.blocked and decision.message:
            note_running_reply(db, run["id"], decision.message)
            return {"text": decision.message}

    rejected = reject_plan(tasks, set())
    if rejected is not None:
        _problem, code = rejected
        raise InvalidPlan(PLAN_FAILURE_MESSAGE, code=code)

    if not tasks:
        return {"text": await _answer(
            db, llm, run, session, text, tasks, finished, results, plan_note, declined,
        )}

    parked = await asyncio.to_thread(
        dispatch_wave, db, run, session, tasks, finished, results, payload,
        extra={"declined": declined} if declined else None,
    )
    if parked is not None:
        return None
    return {"text": await _answer(
        db, llm, run, session, text, tasks, finished, results, plan_note, declined,
    )}


async def _answer(
    db: Database, llm: Any, run: dict[str, Any], session: dict[str, Any], text: str,
    tasks: list[Any], finished: list[str], results: dict[str, dict[str, Any]],
    plan_note: str | None = None,
    declined: dict[str, str] | None = None,
) -> str:
    reply = _answer_from_step(db, run)
    if reply is None:
        rows = list(results.values())
        if declined and (not tasks or declined.get("reason") == "need_file"):
            rows.append(declined_result(declined))
        reply = await compose_answer(
            db, llm, session, text, rows, run_id=run["id"], plan_note=plan_note,
            checkpoint_for=lambda text: checkpoint_state(
                tasks, finished, results,
                extra={
                    "phase": "answer_done",
                    "answer": text,
                    **({"declined": declined} if declined else {}),
                },
            ),
        )
    return reply


def _saved_answer(state: dict[str, Any] | None) -> str | None:
    if not isinstance(state, dict) or state.get("phase") != "answer_done":
        return None
    reply = state.get("answer")
    if isinstance(reply, str) and reply.strip():
        return reply
    return None


def _answer_from_step(db: Database, run: dict[str, Any]) -> str | None:
    """A finished ANSWER step is the full text. A partial `output_json` is not."""
    org_id = str(run.get("org_id") or "")
    if not org_id:
        return None
    trace = db.run_trace(org_id, run["id"]) or {}
    for step in reversed(trace.get("steps") or []):
        if step.get("status") != StepStatus.SUCCEEDED:
            continue
        step_input = step.get("input_json") if isinstance(step.get("input_json"), dict) else {}
        if step_input.get("purpose") != "orchestrator.answer":
            continue
        output = step.get("output_json") if isinstance(step.get("output_json"), dict) else {}
        reply = output.get("text")
        if isinstance(reply, str) and reply.strip():
            return reply
    return None


async def compose_answer(
    db: Database, llm: Any, session: dict[str, Any], text: str,
    results: list[dict[str, Any]], *, run_id: str, plan_note: str | None = None,
    checkpoint_for: Callable[[str], dict[str, Any]] | None = None,
) -> str:
    memory = _session_memory(db, session)
    materials = _materials(results)
    system = attach(build_answer_prompt(materials), memory)
    messages = [
        {"role": m.get("role"), "content": str(m.get("content") or "")}
        for m in prompt_turns(
            list(session.get("history") or []), int(session.get("folded_through") or 0),
            db=db, run_id=run_id,
        )
        if m.get("role") in ("user", "assistant")
    ]
    opening = empty_named_period_line(text, results)
    if plan_note:
        user = f"=== 计划 ===\n{plan_note}\n\n=== 用户 ===\n{text}"
        if materials:
            user += f"\n\n=== 这一轮结果 ===\n{materials}"
    else:
        user = text if not materials else (
            f"=== 用户 ===\n{text}\n\n=== 这一轮结果 ===\n{materials}"
        )
    if opening:
        user = (
            f"=== 开口 ===\n第一句必须逐字是：{opening}\n"
            "不要改写成「月报已生成」或「数据不完整」。报告草稿里其他月份的内容可以接着说。\n\n"
            f"{user}"
        )
    messages.append({"role": "user", "content": user})
    step = db.insert_step(run_id, StepType.MODEL, step_name(StepType.MODEL, None), {"purpose": "orchestrator.answer"})
    step_id = None if step is None else step["id"]

    pace = ReplyPace()
    last: dict[str, Any] = {}

    def publish(
        text: str,
        generation_id: str | None,
        reasoning: str | None,
        *,
        force: bool = False,
    ) -> None:
        """节流写正文。force 是完成时的最后一次，全文没变就不再追加一行。"""
        kwargs: dict[str, Any] = {"generation_id": generation_id}
        if reasoning:
            kwargs["reasoning"] = reasoning
        if not text:
            note_running_reply(db, run_id, text, **kwargs)
            pace.cleared(generation_id)
            return
        now = time.monotonic()
        if force:
            if pace.already(text, generation_id):
                return
        elif not pace.allow(text, generation_id, now):
            return
        note_running_reply(db, run_id, text, **kwargs)
        pace.mark(text, generation_id, now)

    def on_text(
        growing: str,
        generation_id: str | None = None,
        reasoning: str | None = None,
    ) -> None:
        last["text"] = growing
        last["generation_id"] = generation_id
        last["reasoning"] = reasoning
        publish(growing, generation_id, reasoning)

    caught: Exception | None = None
    reply = ""
    try:
        reply = append_detail_preview(
            ensure_empty_period_opening(
                (await model_calls.qwen_text_async(
                    client=llm, system=system, messages=messages,
                    on_text=on_text, db=db, run_id=run_id, step_id=step_id, purpose="orchestrator.answer",
                )).strip() or "How can I help?", opening,
            ),
            results,
        )
    except Exception as err:
        caught = err
        raise
    finally:
        # 开口改写发生在流结束之后，最后一次必须写下改过的全文。失败则补上被节流挡住的半截。
        if caught is None:
            publish(reply, last.get("generation_id"), last.get("reasoning"), force=True)
        elif last.get("text"):
            publish(str(last["text"]), last.get("generation_id"), last.get("reasoning"), force=True)
        if step_id:
            db.finish_step(
                step_id,
                StepStatus.FAILED if caught is not None else StepStatus.SUCCEEDED,
                None if caught is not None else {"text": reply},
                {"message": str(caught)} if caught is not None else None,
                None if caught is not None or checkpoint_for is None else checkpoint_for(reply),
            )
    return reply


def _session_memory(db: Database, session: dict[str, Any]) -> str:
    user_id = session.get("user_id")
    standing = standing_block(db, session["partnership_id"], user_id) if user_id else ""
    return prompt_context(standing, summary_block(session.get("summary")))


def _unusable_plan(db: Database, run: dict[str, Any]) -> str | None:
    """A failed PLAN step already recorded. Resume answers instead of planning again."""
    org_id = str(run.get("org_id") or "")
    if not org_id:
        return None
    trace = db.run_trace(org_id, run["id"]) or {}
    for step in trace.get("steps") or []:
        step_input = step.get("input_json") if isinstance(step.get("input_json"), dict) else {}
        if step_input.get("purpose") != "orchestrator.plan" or step.get("status") != StepStatus.FAILED:
            continue
        error = step.get("error_json") if isinstance(step.get("error_json"), dict) else {}
        if error.get("message") == PLAN_UNUSABLE_NOTE or error.get("code") in {
            "invalid_json", "tasks_not_array", "plan_cycle", "plan_truncated",
        }:
            return PLAN_UNUSABLE_NOTE
    return None


def _open_po(session: dict[str, Any]) -> bool:
    stage = str(session.get("stage") or "")
    return stage in ("gathering", "confirm") or bool(session.get("confirm_token"))


def empty_named_period_line(message: str, results: list[dict[str, Any]]) -> str | None:
    """First sentence when the report already knows the named month has no rows."""
    from ..report.charts import period_label
    from ..report.metrics import period_from_message

    period = period_from_message(message)
    empty = False
    for result in results:
        payload = result.get("payload") if isinstance(result.get("payload"), dict) else None
        if not payload:
            continue
        if payload.get("named_period_empty") is True:
            empty = True
            period = period or payload.get("named_period")
    if not empty or not period:
        return None
    label = period_label(str(period))
    return f"{label}没有数据。" if label else None


def detail_preview_lines(results: list[dict[str, Any]]) -> list[str]:
    """明细被截短时，用查询得到的总行数写一句固定说明。合计类结果行数等于展示行数，不会走到这里。"""
    lines: list[str] = []
    seen: set[tuple[int, int]] = set()
    for result in results:
        if result.get("ok") is False:
            continue
        payload = result.get("payload") if isinstance(result.get("payload"), dict) else None
        if payload is None or payload.get("ok") is False or not isinstance(payload.get("rows"), list):
            continue
        view = prompt_view(
            payload["rows"], columns=payload.get("columns"),
            row_count=payload.get("row_count"), truncated=bool(payload.get("truncated")),
        )
        shown = int(view["shown_rows"])
        total = int(view["row_count"])
        if shown <= 0 or shown >= total or (total, shown) in seen:
            continue
        seen.add((total, shown))
        lines.append(
            f"一共 {total} 行，这里是前 {shown} 行。如果您有想优先查看的数据，可以告诉我排序要求。"
        )
    return lines


def append_detail_preview(reply: str, results: list[dict[str, Any]]) -> str:
    extra = [line for line in detail_preview_lines(results) if line not in (reply or "")]
    if not extra:
        return reply
    return (reply or "").rstrip() + "\n\n" + "\n".join(extra)


def ensure_empty_period_opening(reply: str, line: str | None) -> str:
    """Keep the model's wording, but the named empty month must lead."""
    if not line:
        return reply
    required = line.rstrip("。") + "。"
    text = (reply or "").strip()
    if text.startswith(required.rstrip("。")):
        return text
    first = text.split("。", 1)[0]
    if "没有数据" in first:
        return text
    return required + text


def _materials(results: list[dict[str, Any]]) -> str:
    """Every child result reaches ANSWER, including failed and skipped ones."""
    if not results:
        return ""
    rendered: list[dict[str, Any]] = []
    for result in results:
        item = dict(result)
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else None
        if payload is not None and isinstance(payload.get("rows"), list):
            # Same view as every other prose model; the full rows stay behind `rows_handle`.
            payload = {**payload, **prompt_view(
                payload["rows"], columns=payload.get("columns"),
                row_count=payload.get("row_count"), truncated=bool(payload.get("truncated")),
            )}
            item["payload"] = payload
        if isinstance(item.get("payload"), dict) and "charts" in item["payload"]:
            # The option JSON is for the chat window. The answer only needs to know what was drawn.
            drawn = item["payload"].get("charts") or []
            item["payload"] = {
                **{k: v for k, v in item["payload"].items() if k != "charts"},
                "charts_drawn": [str(c.get("title") or "") for c in drawn if isinstance(c, dict)],
            }
        if item.get("quota_exhausted") or item.get("error") in ("COST_BUDGET_EXCEEDED", "QUOTA_EXCEEDED"):
            item["error"] = "没有生成"
            item.pop("quota_exhausted", None)
        rendered.append(item)
    return json.dumps(rendered, ensure_ascii=False, default=str)
