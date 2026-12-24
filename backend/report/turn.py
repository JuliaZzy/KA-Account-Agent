"""对话里的销售报告，一次写成草稿。

Planner：参照已有目录，针对每一个 section 规划问题和检索，摘要和风险因为需要依据已有数据，第一轮先留空。
关键指标用固定 SQL 取合同目标和期间合计，其余取数问题走 text2sql
规划只给业绩和库存写数据库问题，给下一周期计划写网页检索。关键指标、摘要、问题与风险的问题和检索都留空。
关键指标用固定 SQL 取合同目标和期间合计。其余问题走 text2sql 的 ReAct：同一个问题里看表、跑 SQL、给上一次成功查询打分，SQL 最多 3 次。80 分只用来留下已经满意的旧结果，不换问题重查。
业绩和库存两节画图。下一周期计划的网页检索和取数同一波派发。
查回的行交给一次模型调用写出四个独立的 analyze 函数，失败只修那一个，再交给撰写。四节正文在报表 worker 里同时写，摘要和问题与风险仍等正文。
出图按查询绑定：规划之后由代码给问题打 pie_category / trend / bar，一组结果最多一张图。模型只选出图型和列，ECharts option 由代码按这些列的真实行填上。没有列角色、或选出的列角色不合法，就不画，也不走 code.fix。
出图和洞察在报表 worker 里同时打模型，不另开子 Run。
代码根据已经查出的行标风险；有标记才写问题与风险，没有就整节不写，不再补查。
这一节写完再写摘要。
整份写完后先跑代码硬检查，再打分。85 分及以上过关。低于 85 分只重写扣分的那几节，默认两轮。
草稿留在会话里。用户确认后写入 narrative_reports，不写入 sales_reports。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from ..codefix import format_failures
from ..codefix.fix import with_reflection_async
from ..db import Database, utcnow
from ..llm import calls as model_calls
from ..llm.calls import tool_limit
from ..llm.context import bind_activity_sections
from ..memory import actor_id, attach, prompt_turns
from ..resilience import classify, hands_off_to_worker
from ..resilience.decision import optional_failure
from ..text2sql import QueryResult
from ..text2sql.table_metadata import catalog_text, scope_views
from ..text2sql.text2sql import _json_rows, llm_result_view, prompt_view
from ..tools.web_search import search
from .analyze import risk_flags
from .charts import (
    ChartDecision,
    binding_error,
    binding_preflight,
    chart_from_rows,
    chart_role,
    chart_user_hint,
    decision_period,
    parse_chart_binding,
    pie_category_question,
    skip_note,
    skip_reason,
    wants_category_pie,
)
from .check import (
    build_numbers,
    chapter_numbers,
    hard_issues,
    strip_annotations,
    strip_budget_errors,
)
from .prompt import (
    CHART_GENERATION_PROMPT,
    CODE_WIZARD_PROMPT,
    CODE_WIZARDS_PROMPT,
    REPORT_QUESTIONS_PROMPT,
    REPORT_REVIEW_PROMPT,
    REPORT_REVISE_PROMPT,
    SECTIONS,
    SUMMARY_PROMPT,
    WRITING_PROMPT,
    outline_text,
)
from .wizard import execute

MAX_SECTION_QUESTIONS = 3
MAX_SECTION_SEARCHES = 5
PASS_SCORE = 85
MAX_REVIEW_ROUNDS = 2
_CHAPTER_POINTS = 20
_REQUIRED_CHAPTERS = ("关键指标", "摘要", "业绩表现", "库存情况", "下一周期计划")
_QUESTION = 2_000
_SEARCH = 200
_SNIPPET = 300
_FALLBACK = "这个合作关系最近的订单和动销"
_SCHEMA_PURPOSE = {
    "report_plan": "report.optional",
    "report_charts": "report.optional",
    "code_wizards": "report.optional",
    "code_wizard": "report.optional",
    "report_section": "report.write",
    "report_review": "report.review",
    "report_revise": "report.revise",
}


def purpose_for_schema(schema: dict[str, Any] | None) -> str:
    """Split the old catch-all `report` budget: writes, review, and the rest."""
    name = (schema or {}).get("name") if isinstance(schema, dict) else None
    return _SCHEMA_PURPOSE.get(str(name or ""), "report")


@dataclass(frozen=True)
class _RunTrace:
    db: Database | None = None
    run_id: str | None = None
    step_id: str | None = None

async def _call_json_async(
    llm: Any,
    *,
    model: str,
    system: str,
    messages: list[dict[str, Any]],
    schema: dict[str, Any] | None = None,
    temperature: float = 0.0,
    trace: _RunTrace | None = None,
    purpose: str | None = None,
) -> dict[str, Any]:
    """和 _call_json 选同一家模型。必须在已经跑着的事件循环里调用。"""
    purpose = purpose or purpose_for_schema(schema)
    ledger: dict[str, Any] = {"purpose": purpose}
    if trace is not None and trace.db is not None and trace.run_id and trace.step_id:
        ledger.update(db=trace.db, run_id=trace.run_id, step_id=trace.step_id)
    del model
    if purpose == "report.review":
        return await model_calls.qwen_json_async(
            system=system, messages=messages, schema=schema, temperature=temperature,
            client=llm, **ledger,
        )
    return await model_calls.deepseek_json_async(
        system=system, messages=messages, schema=schema, temperature=temperature,
        client=llm, **ledger,
    )

@dataclass(frozen=True)
class ReportDraft:
    text: str
    charts: list[dict[str, Any]]
    web_notes: list[str]
    warnings: list[str]
    data_query: dict[str, Any] | None
    series: list[dict[str, Any]] = field(default_factory=list)
    title: str = ""
    chart_status: list[dict[str, Any]] = field(default_factory=list)
    named_period: str | None = None
    named_period_empty: bool = False
    degraded: list[dict[str, str]] = field(default_factory=list)
    # 写作时的 E 编号表。评分和 judge 读这一份，不另从查询行重编。
    evidence_lines: str = ""


@dataclass
class _Ask:
    id: str
    question: str
    result: QueryResult


@dataclass
class _Search:
    query: str
    ok: bool
    results: list[dict[str, str]]
    error: str | None


def plan_schema() -> dict[str, Any]:
    return {
        "name": "report_plan", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "title": {"type": "string"},
                "sections": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "id": {"type": "string", "enum": [section["id"] for section in SECTIONS]},
                        "questions": {"type": "array", "items": {"type": "string"}},
                        "searches": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["id", "questions", "searches"],
                }},
            },
            "required": ["title", "sections"],
        },
    }


def code_wizard_schema() -> dict[str, Any]:
    return {
        "name": "code_wizard", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
        },
    }


_INSIGHT_SECTION_IDS = tuple(
    str(section["id"]) for section in SECTIONS if section["id"] not in {"summary", "risks"}
)
# Fixed sentences. The reviewer is told to leave them in place.
CHART_GAP = "本节图表暂缺"
INSIGHT_GAP = "本节洞察暂缺"


def code_wizards_schema() -> dict[str, Any]:
    properties = {sid: {"type": "string"} for sid in _INSIGHT_SECTION_IDS}
    return {
        "name": "code_wizards", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": properties,
            "required": list(_INSIGHT_SECTION_IDS),
        },
    }


def section_schema() -> dict[str, Any]:
    return {
        "name": "report_section", "strict": False,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "content": {"type": "string"},
                "key_points": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["content", "key_points"],
        },
    }


def chart_schema() -> dict[str, Any]:
    """模型只交图型和列。ECharts 的坐标轴和 series 由代码填，所以这里不收 option。"""
    return {
        "name": "report_charts", "strict": False,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "charts": {"type": "array", "maxItems": 1, "items": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "type": {"type": "string", "enum": ["line", "bar", "pie", "horizontal_bar"]},
                        "title": {"type": "string"},
                        "subtitle": {"type": "string"},
                        "category_col": {"type": "string"},
                        "value_col": {"type": "string"},
                        "value_cols": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["type", "title", "category_col"],
                }},
            },
            "required": ["charts"],
        },
    }


@dataclass(frozen=True)
class SectionPlan:
    id: str
    title: str
    brief: str
    sql: bool
    chart: bool
    search: bool
    require_search: bool
    questions: list[str]
    searches: list[str]


def default_searches(today: date) -> dict[str, list[str]]:
    """Public lookups used when a section that must search comes back empty."""
    return {
        "next": [
            f"{today.year}年{today.month}月 零售档期 促销热点",
            "即将到来的节假日 零售促销",
        ],
    }


def _clean(items: Any, cap: int, limit: int) -> list[str]:
    kept: list[str] = []
    seen: set[str] = set()
    if not isinstance(items, list):
        return kept
    for item in items:
        if len(kept) >= cap or not isinstance(item, str):
            continue
        text = " ".join(item.split())[:limit]
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        kept.append(text)
    return kept


@dataclass(frozen=True)
class RiskPlan:
    write: bool
    questions: list[str]
    searches: list[str]


def planned_questions(planned: list[SectionPlan]) -> list[str]:
    """Distinct questions in plan order. Risks stays empty until after the chapters."""
    seen: set[str] = set()
    asked: list[str] = []
    for section in planned:
        for question in section.questions:
            key = question.casefold()
            if key in seen:
                continue
            seen.add(key)
            asked.append(question)
    return asked


def asks_from_payloads(
    planned: list[SectionPlan],
    results: dict[str, dict[str, Any]],
    questions: list[tuple[str, str]],
) -> tuple[list[_Ask], dict[str, list[_Ask]], list[str]]:
    """Rebuild the first query wave from child `data.query` payloads."""
    asked: list[_Ask] = []
    by_question: dict[str, _Ask] = {}
    failures: list[str] = []
    for task_id, question in questions:
        item = _ask_from_result(task_id, question, results.get(task_id) or {})
        asked.append(item)
        by_question[question.casefold()] = item
        if item.result.handoff:
            failures.append(item.result.handoff)
    by_section: dict[str, list[_Ask]] = {section.id: [] for section in planned}
    for section in planned:
        for question in section.questions:
            item = by_question.get(question.casefold())
            if item is not None:
                by_section[section.id].append(item)
    return asked, by_section, failures


def planned_searches(planned: list[SectionPlan]) -> list[str]:
    """Distinct web queries in plan order."""
    return _search_queries(planned)


def searches_from_payloads(
    queries: list[tuple[str, str]],
    results: dict[str, dict[str, Any]],
) -> list[_Search]:
    """Rebuild the first-wave web_search children."""
    found: list[_Search] = []
    for task_id, query in queries:
        found.append(_search_from_result(query, results.get(task_id) or {}))
    return found


def merge_extra_asks(
    asked: list[_Ask],
    by_section: dict[str, list[_Ask]],
    questions: list[tuple[str, str]],
    results: dict[str, dict[str, Any]],
    *,
    section_id: str = "risks",
) -> list[str]:
    """Append extra data-query results. Kept for reconstructing older traces."""
    notes: list[str] = []
    seen = {item.question.casefold(): item for item in asked}
    bucket = by_section.setdefault(section_id, [])
    have = {item.id for item in bucket}
    for task_id, question in questions:
        item = seen.get(question.casefold())
        if item is None:
            item = _ask_from_result(task_id, question, results.get(task_id) or {})
            seen[question.casefold()] = item
            asked.append(item)
            if item.result.handoff:
                notes.append(item.result.handoff)
        if item.id not in have:
            have.add(item.id)
            bucket.append(item)
    return notes


def _ask_from_result(task_id: str, question: str, result: dict[str, Any]) -> _Ask:
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else result
    if not isinstance(payload, dict):
        payload = {}
    return _Ask(task_id, question, _query_result(payload))


def _query_result(raw: dict[str, Any]) -> QueryResult:
    return QueryResult(
        ok=bool(raw.get("ok")),
        sql=raw.get("sql") if isinstance(raw.get("sql"), str) else None,
        rows=list(raw.get("rows") or []) if isinstance(raw.get("rows"), list) else [],
        row_count=int(raw.get("row_count") or 0),
        columns=[str(column) for column in raw.get("columns") or [] if column],
        error=raw.get("error") if isinstance(raw.get("error"), str) else None,
        error_type=raw.get("error_type") if isinstance(raw.get("error_type"), str) else None,
        tables=[str(name) for name in raw.get("tables") or [] if name],
        log_id=raw.get("log_id") if isinstance(raw.get("log_id"), int) else None,
        handoff=str(raw.get("handoff") or ""),
        score=raw.get("score") if isinstance(raw.get("score"), int) else None,
        truncated=bool(raw.get("truncated")),
        missing_columns=[str(column) for column in raw.get("missing_columns") or [] if column],
        column_roles=dict(raw.get("column_roles") or {}) if isinstance(raw.get("column_roles"), dict) else {},
    )


def parse_risk_plan(raw: Any) -> RiskPlan:
    """A false or unreadable decision writes nothing. Questions on that decision are dropped."""
    if not isinstance(raw, dict) or raw.get("write") is not True:
        return RiskPlan(False, [], [])
    return RiskPlan(
        True,
        _clean(raw.get("questions"), MAX_SECTION_QUESTIONS, _QUESTION),
        _clean(raw.get("searches"), MAX_SECTION_SEARCHES, _SEARCH),
    )


def parse_report_title(raw: Any) -> str:
    """The document title from the plan. A missing or blank one stays empty."""
    if not isinstance(raw, dict):
        return ""
    return " ".join(str(raw.get("title") or "").split())[:80]


def parse_plan(raw: Any, *, today: date | None = None) -> list[SectionPlan]:
    """Keep the six sections. Questions are only the ones the model wrote.

    Risks stays empty. Flags for that section come from the already-fetched rows.
    Metrics questions are dropped: that chapter runs templated SQL at resume.
    """
    today = today or utcnow().date()
    supplied: dict[str, dict[str, Any]] = {}
    if isinstance(raw, dict):
        for item in raw.get("sections") or []:
            if not isinstance(item, dict):
                continue
            sid = str(item.get("id") or "")
            if sid and sid not in supplied:
                supplied[sid] = item
    defaults = default_searches(today)
    planned: list[SectionPlan] = []
    for section in SECTIONS:
        item = supplied.get(str(section["id"]))
        questions: list[str] = []
        searches: list[str] = []
        if section["sql"] and section["id"] not in {"risks", "metrics"}:
            questions = _clean((item or {}).get("questions"), MAX_SECTION_QUESTIONS, _QUESTION) if item else []
        if section["search"] and section["id"] != "risks":
            if item is not None and "searches" in item:
                searches = _clean(item.get("searches"), MAX_SECTION_SEARCHES, _SEARCH)
            if section["require_search"] and not searches:
                searches = list(defaults.get(str(section["id"]), []))
        planned.append(SectionPlan(
            id=str(section["id"]),
            title=str(section["title"]),
            brief=str(section["brief"]),
            sql=bool(section["sql"]),
            chart=bool(section["chart"]),
            search=bool(section["search"]),
            require_search=bool(section["require_search"]),
            questions=questions,
            searches=searches,
        ))
    return planned


def ensure_chart_questions(planned: list[SectionPlan], message: str) -> list[SectionPlan]:
    """If the user asked for a category pie, make sure performance has a query that can draw it."""
    if not wants_category_pie(message):
        return planned
    filled: list[SectionPlan] = []
    for section in planned:
        if section.id != "performance":
            filled.append(section)
            continue
        if any(chart_role(question, message) == "pie_category" for question in section.questions):
            filled.append(section)
            continue
        question = pie_category_question(message)
        questions = list(section.questions)
        if len(questions) < MAX_SECTION_QUESTIONS:
            questions.append(question)
        else:
            replaced = False
            for index, existing in enumerate(questions):
                if chart_role(existing, message) != "trend":
                    questions[index] = question
                    replaced = True
                    break
            if not replaced:
                questions[-1] = question
        filled.append(replace(section, questions=questions))
    return filled


async def _iter_after_queries(
    db: Database, llm: Any, *, planned: list[SectionPlan], report_title: str,
    asked: list[_Ask], by_section: dict[str, list[_Ask]], failures: list[str],
    message: str, history: list[dict[str, Any]], remembered: str, folded_through: int,
    partnership_id: str, brand_id: str, distributor_id: str, session_id: str,
    search_fn: Any = None, trace: _RunTrace | None = None,
    found: list[_Search] | None = None,
) -> Any:
    """查数之后的正文。风险用已经查回的行来标，不再开第二轮查询。

    调用方已经带着检索结果时用 `found`。没有就在这里查。
    """
    from ..orchestrator.status import status

    async with tool_limit():
        asked, by_section = await asyncio.to_thread(
            _attach_metrics, db, message, planned, asked, by_section,
            partnership_id=partnership_id, brand_id=brand_id, distributor_id=distributor_id,
            session_id=session_id, trace=trace,
        )
        await asyncio.to_thread(
            _hydrate_full_rows, db, asked, partnership_id=partnership_id,
            distributor_id=distributor_id, brand_id=brand_id, session_id=session_id,
        )
    if found is None:
        yield status("report-news", "新闻", "正在看热点和节假日", state="running")

        async def lookup_one(query: str) -> _Search:
            async with tool_limit():
                return await asyncio.to_thread(_lookup, query, search_fn or search)

        found = list(await asyncio.gather(*[lookup_one(query) for query in _search_queries(planned)]))
    yield status("report-news", "新闻", f"看了 {len(found)} 条检索", state="done")

    yield status("report-chart", "图表", "正在给业绩和库存配图", state="running")
    yield status("report-insight", "洞察", "正在按章节计算", state="running")
    _, evidence_lines = build_numbers({"query_results": _query_results(asked)})
    query_results = _query_results(asked, include_full=True)
    (
        charts, charts_for, chart_failures, insights_by_section, insight_errors,
        insight_failures, chart_decisions, degraded,
    ) = await _charts_and_insights_async(
        llm, message, planned, by_section, query_results, trace, evidence_lines=evidence_lines,
    )
    yield status("report-chart", "图表", f"{len(charts)} 张图" if charts else "这组数不画图", state="done")
    insight_count = sum(len(items) for items in insights_by_section.values())
    yield status("report-insight", "洞察", f"{insight_count} 条" if insight_count else "没有算出洞察", state="done")

    yield status("report-write", "正文", "正在写关键指标、业绩、库存和下一周期计划", state="running")
    e_numbers, evidence_lines = build_numbers({
        "query_results": _query_results(asked),
        "insights": [
            {"section": sid, **item}
            for sid, items in insights_by_section.items()
            for item in items
        ],
    })
    texts = await _write_body_sections_async(
        llm, message, history, planned, by_section, found, charts_for, insights_by_section,
        remembered=remembered, folded_through=folded_through, trace=trace,
        chart_decisions=chart_decisions, degraded=degraded, evidence_lines=evidence_lines,
    )
    written = sum(
        1 for section in planned
        if section.id not in {"summary", "risks"} and texts.get(section.id, "").strip()
    )
    yield status("report-write", "正文", f"{written} 节已写完", state="done")

    yield status("report-risks", "问题与风险", "正在根据查询结果标风险", state="running")
    flags = risk_flags(query_results, today=utcnow().date())
    if flags:
        insights_by_section["risks"] = flags
    async for item in _iter_from_risks(
        db, llm, planned=planned, report_title=report_title, asked=asked, by_section=by_section,
        failures=failures, charts=charts, charts_for=charts_for, chart_failures=chart_failures,
        found=found, insights_by_section=insights_by_section, insight_failures=insight_failures,
        insight_errors=insight_errors, texts=texts,
        message=message, history=history, remembered=remembered, folded_through=folded_through,
        trace=trace, write=bool(flags), chart_decisions=chart_decisions, degraded=degraded,
        e_numbers=e_numbers,
    ):
        yield item


async def _iter_from_risks(
    db: Database, llm: Any, *, planned: list[SectionPlan], report_title: str,
    asked: list[_Ask], by_section: dict[str, list[_Ask]], failures: list[str],
    charts: list[dict[str, Any]], charts_for: dict[str, list[dict[str, Any]]],
    chart_failures: list[str], found: list[_Search],
    insights_by_section: dict[str, list[dict[str, Any]]], insight_failures: list[str],
    insight_errors: list[str], texts: dict[str, str],
    message: str, history: list[dict[str, Any]], remembered: str, folded_through: int,
    trace: _RunTrace | None = None, write: bool,
    chart_decisions: list[ChartDecision] | None = None,
    degraded: list[dict[str, str]] | None = None,
    e_numbers: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any] | ReportDraft]:
    """Write risks from flags (if any), then summary and review."""
    from ..orchestrator.status import status

    evidence, pack_numbers, pack_table = _numbered_evidence(
        asked, insights_by_section, found, charts, chart_decisions or [],
    )
    e_numbers = pack_numbers or e_numbers or {}
    chapter_report = _assemble(
        [section for section in planned if section.id not in {"summary", "risks"}], texts,
    )
    number_issues = [
        item for item in hard_issues(chapter_report, message=message, evidence=evidence, numbers=e_numbers)
        if item.get("issue_type") == "hallucination"
    ]
    if number_issues:
        revised = await _revise_report_async(
            llm, message=message, report=chapter_report, score=0, chapters=[], issues=number_issues,
            evidence=evidence, remembered=remembered, planned=planned, by_section=by_section,
            trace=trace,
        )
        if revised.strip():
            for _heading, title, body in split_report_sections(revised):
                section_id = _SECTION_ID.get(title)
                if section_id and section_id not in {"summary", "risks"}:
                    texts[section_id] = body.strip()
            chapter_report = _assemble(
                [section for section in planned if section.id not in {"summary", "risks"}], texts,
            )
    c_numbers, c_table = chapter_numbers(chapter_report)
    numbers = {**e_numbers, **c_numbers}
    evidence_lines = "\n".join(part for part in (pack_table, c_table) if part)

    if write:
        risks_section = next(section for section in planned if section.id == "risks")
        yield status("report-risks", "问题与风险", "正在写这一节", state="running")
        content, _points = await _write_section_async(
            llm, message, history, risks_section, _asks_for(risks_section, by_section), found, [],
            _insights_for(risks_section, insights_by_section),
            remembered=remembered, folded_through=folded_through, prior=_body_for_summary(planned, texts),
            trace=trace, evidence_lines=evidence_lines,
        )
        if content.strip():
            texts["risks"] = finish_section(content, [])
            yield status("report-risks", "问题与风险", "已写完", state="done")
        else:
            insights_by_section.pop("risks", None)
            yield status("report-risks", "问题与风险", "看过之后这一节不写", state="done")
    else:
        yield status("report-risks", "问题与风险", "查询结果里没有要单写的问题", state="done")

    yield status("report-summary", "摘要", "正在根据已写章节写摘要", state="running")
    summary_text, _points = await _write_summary_async(
        llm, message, history, _body_for_summary(planned, texts),
        remembered=remembered, folded_through=folded_through,
        trace=trace, evidence_lines=evidence_lines,
    )
    texts["summary"] = finish_section(strip_chart_refs(summary_text), []) or "摘要没有写成。"
    yield status("report-summary", "摘要", "摘要已写完", state="done")

    report = _assemble(planned, texts) or "The report draft is empty."
    yield status("report-review", "审核", "正在给整份报告打分", state="running")
    report, score, review_error = await _review_rounds_async(
        llm, message=message, report=report, evidence=evidence, remembered=remembered,
        planned=planned, charts_for=charts_for, by_section=by_section, trace=trace,
        numbers=numbers,
    )
    if review_error or score is None:
        review_note = "审核没有完成"
    elif score >= PASS_SCORE:
        review_note = f"{score} 分，过关"
    else:
        review_note = f"{score} 分，未过关"
    yield status("report-review", "审核", review_note, state="done")
    report = finish_report(report, planned, charts_for, degraded or [])

    warnings = _warnings(asked, found)
    warnings.extend(failures)
    warnings.extend(chart_failures)
    warnings.extend(insight_failures)
    if insight_errors and not insight_failures:
        warnings.append("Insights were not computed: " + "; ".join(insight_errors)[:160])
    if review_error:
        warnings.append(f"报告审核没有完成: {review_error[:160]}")
    drawable = any(
        item.result.ok and skip_reason(
            chart_role(item.question, message),
            item.result.full_rows if item.result.full_rows is not None else item.result.rows,
            item.result.columns or _column_names(
                item.result.full_rows if item.result.full_rows is not None else item.result.rows
            ),
        ) is None
        for section in planned if section.chart
        for item in by_section[section.id]
    )
    if drawable and not charts:
        warnings.append("业绩表现和库存情况没有画成图")
    from .metrics import named_period_absent, period_from_message

    named_period = period_from_message(message)
    m2 = next((item for item in asked if item.id == "m2"), None)
    named_empty = bool(
        named_period
        and m2 is not None
        and m2.result.ok
        and named_period_absent(named_period, m2.result.rows)
    )
    yield ReportDraft(
        text=report,
        charts=charts,
        web_notes=_notes(found),
        warnings=warnings,
        data_query=_mark(asked),
        series=series_payload(asked),
        title=report_title,
        chart_status=[item.as_dict() for item in chart_decisions or []],
        named_period=named_period,
        named_period_empty=named_empty,
        degraded=list(degraded or []),
        evidence_lines=pack_table,
    )



async def _plan_async(
    llm: Any, *, message: str, history: list[dict[str, Any]], hint: str | None,
    remembered: str = "", folded_through: int = 0, trace: _RunTrace | None = None,
) -> tuple[list[SectionPlan], str]:
    recent = "\n".join(
        f"{turn['role']}: {str(turn.get('content') or '')[:500]}"
        for turn in prompt_turns(
            history, folded_through,
            db=None if trace is None else trace.db,
            run_id=None if trace is None else trace.run_id,
        )
        if turn.get("role") in ("user", "assistant") and str(turn.get("content") or "").strip()
    )
    user = (
        f"=== 今天 ===\n{utcnow().date().isoformat()}\n\n"
        f"=== 最近对话 ===\n{recent or '（无）'}\n\n"
        f"=== 规划问题 ===\n{(hint or '').strip() or '（无）'}"
    )
    try:
        raw = await _call_json_async(
            llm,
            model=model_calls.DEEPSEEK_FLASH,
            system=attach(REPORT_QUESTIONS_PROMPT.format(
                max_questions=MAX_SECTION_QUESTIONS,
                max_searches=MAX_SECTION_SEARCHES,
                message=(message or "").strip()[:4000] or "（无文字）",
                database_structure=catalog_text(),
                outline=outline_text(),
            ), remembered),
            messages=[{"role": "user", "content": user}],
            schema=plan_schema(), 
            temperature=0,
            trace=trace,
        )
    except Exception as exc:
        if hands_off_to_worker(classify(exc)):
            raise
        raw = {}
    planned = ensure_chart_questions(parse_plan(raw, today=utcnow().date()), message)
    return planned, parse_report_title(raw)


def _fill_risks(planned: list[SectionPlan], questions: list[str], searches: list[str]) -> list[SectionPlan]:
    """Replace the empty risks slot with the questions and searches chosen after the chapters."""
    filled: list[SectionPlan] = []
    for section in planned:
        if section.id != "risks":
            filled.append(section)
            continue
        filled.append(SectionPlan(
            id=section.id, title=section.title, brief=section.brief,
            sql=section.sql, chart=section.chart, search=section.search,
            require_search=section.require_search, questions=questions, searches=searches,
        ))
    return filled




def _asks_for(section: SectionPlan, by_section: dict[str, list[_Ask]]) -> list[_Ask]:
    """Next period and risks read the performance and inventory rows. They do not query again."""
    asked = list(by_section[section.id])
    if section.id not in {"next", "risks"}:
        return asked
    seen = {item.id for item in asked}
    for source in ("performance", "inventory"):
        for item in by_section.get(source, []):
            if item.id in seen:
                continue
            seen.add(item.id)
            asked.append(item)
    return asked


def _search_queries(planned: list[SectionPlan]) -> list[str]:
    queries: list[str] = []
    seen: set[str] = set()
    for section in planned:
        for query in section.searches:
            key = query.casefold()
            if key in seen:
                continue
            seen.add(key)
            queries.append(query)
    return queries


def _lookup(query: str, search_fn: Any) -> _Search:
    try:
        rows = search_fn(query) or []
    except Exception as err:
        return _Search(query=query, ok=False, results=[], error=str(err).split("\n", 1)[0][:200])
    return _Search(query=query, ok=True, results=_search_hits(rows), error=None)


def _search_from_result(query: str, result: dict[str, Any]) -> _Search:
    payload = result.get("payload") if isinstance(result.get("payload"), dict) else result
    if not isinstance(payload, dict):
        payload = {}
    nested = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    error = result.get("error") or payload.get("error")
    ok = result.get("ok", payload.get("ok"))
    if ok is False or error:
        return _Search(
            query=query, ok=False, results=[],
            error=str(error or "search failed").split("\n", 1)[0][:200],
        )
    rows = nested.get("results") if isinstance(nested, dict) else None
    if rows is None and not result:
        return _Search(query=query, ok=False, results=[], error="search result missing")
    return _Search(query=query, ok=True, results=_search_hits(rows), error=None)


def _search_hits(rows: Any) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    if not isinstance(rows, list):
        return hits
    for row in rows[:5]:
        if not isinstance(row, dict):
            continue
        hits.append({
            "title": str(row.get("title") or "").strip()[:160],
            "snippet": str(row.get("snippet") or "").strip()[:_SNIPPET],
            "url": str(row.get("url") or "").strip()[:300],
        })
    return hits


def _echarts_charts(specs: Any) -> list[dict[str, Any]]:
    """Keep charts that already carry an ECharts option."""
    if not isinstance(specs, list):
        return []
    kept: list[dict[str, Any]] = []
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        option = spec.get("echarts_option")
        title = str(spec.get("title") or "").strip()
        if not title or not isinstance(option, dict) or not option:
            continue
        kept.append({
            "id": str(spec.get("id") or f"chart_{len(kept) + 1:03d}"),
            "title": title[:120],
            "subtitle": str(spec.get("subtitle") or "").strip()[:120],
            "type": str(spec.get("type") or ""),
            "echarts_option": option,
        })
    return kept


def _attach_metrics(
    db: Database, message: str, planned: list[SectionPlan],
    asked: list[_Ask], by_section: dict[str, list[_Ask]], *,
    partnership_id: str, brand_id: str, distributor_id: str, session_id: str,
    trace: _RunTrace | None = None,
) -> tuple[list[_Ask], dict[str, list[_Ask]]]:
    """Fill the metrics chapter from templated SQL. Skipped when that chapter is absent."""
    if not any(section.id == "metrics" for section in planned):
        return asked, by_section
    from .metrics import fetch_metric_results

    extras = fetch_metric_results(
        db, message=message, partnership_id=partnership_id, brand_id=brand_id,
        distributor_id=distributor_id, session_id=session_id,
        run_id=None if trace is None else trace.run_id,
    )
    bucket = by_section.setdefault("metrics", [])
    have = {item.id for item in asked}
    for qid, question, result in extras:
        if qid in have:
            continue
        item = _Ask(qid, question, result)
        asked.append(item)
        bucket.append(item)
        have.add(qid)
    return asked, by_section


def _hydrate_full_rows(
    db: Database, asked: list[_Ask], *, partnership_id: str, brand_id: str,
    distributor_id: str, session_id: str,
) -> None:
    """Load complete rows for code/chart consumers; prose paths keep the bounded view."""
    from ..text2sql.text2sql import _scope_params

    params = _scope_params(partnership_id, brand_id, distributor_id, actor_id(db, session_id))
    for item in asked:
        result = item.result
        if not result.ok or not result.log_id or result.full_rows is not None:
            continue
        try:
            rows = db.load_text2sql_rows(result.log_id, partnership_id, scope_views(), params)
        except Exception:
            continue
        result.full_rows = _json_rows(rows)



def _note_degraded(
    bucket: list[dict[str, str]] | None, section: str, step: str, exc: BaseException,
) -> None:
    if optional_failure(exc).action != "degrade":
        raise exc
    if bucket is None:
        return
    bucket.append({"section": section, "step": step, "code": classify(exc).code})


def _degrade(result: Any, *, step: str, sections: list[str], empty: Any) -> tuple[Any, list[dict[str, str]]]:
    """Keep an optional step's failure inside that step.

    A spent quota still fails the report. Cancellation and other non-Exception
    signals propagate. Everything else becomes an empty result plus one record
    per section.
    """
    if isinstance(result, BaseException) and not isinstance(result, Exception):
        raise result
    if isinstance(result, Exception):
        if optional_failure(result).action != "degrade":
            raise result
        code = classify(result).code
        rows = [{"section": section, "step": step, "code": code} for section in sections]
        if not rows:
            rows = [{"section": "", "step": step, "code": code}]
        return empty, rows
    return result, []


def _gap_lines(section_id: str, degraded: list[dict[str, str]]) -> list[str]:
    steps = {row.get("step") for row in degraded if row.get("section") == section_id}
    lines: list[str] = []
    if "report_charts" in steps:
        lines.append(CHART_GAP)
    if "code_wizards" in steps or "code_wizard" in steps:
        lines.append(INSIGHT_GAP)
    return lines


def _append_gaps(text: str, lines: list[str]) -> str:
    body = text or ""
    for line in lines:
        if line not in body:
            body = f"{body.rstrip()}\n\n{line}".strip()
    return body


def restore_degraded_notes(
    report: str, planned: list[SectionPlan], degraded: list[dict[str, str]],
) -> str:
    """Put the fixed sentences back after review, which may rewrite a section."""
    if not degraded:
        return report
    rebuilt: list[str] = []
    for part in re.split(r"(?=^##\s+)", report or "", flags=re.M):
        if not part.strip():
            continue
        lines = part.split("\n", 1)
        heading = lines[0]
        body = lines[1] if len(lines) > 1 else ""
        if heading.startswith("##"):
            sid = _section_heading_id(heading, planned) or ""
            body = _append_gaps(body, _gap_lines(sid, degraded))
            rebuilt.append(heading + ("\n\n" + body.strip() if body.strip() else ""))
        else:
            rebuilt.append(part.strip())
    return "\n\n".join(part for part in rebuilt if part.strip())


async def _draw_charts_async(
    llm: Any, message: str, planned: list[SectionPlan], by_section: dict[str, list[_Ask]],
    trace: _RunTrace | None = None, degraded: list[dict[str, str]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[str], list[ChartDecision]]:
    """和 _draw_charts 同一套图。一张图失败只缺那一张，其余照常。"""
    charts: list[dict[str, Any]] = []
    charts_for: dict[str, list[dict[str, Any]]] = {}
    used_chart_ids: set[str] = set()
    chart_failures: list[str] = []
    decisions: list[ChartDecision] = []
    jobs = [
        (section, item)
        for section in planned if section.chart
        for item in by_section.get(section.id) or []
    ]

    async def draw_one(section: SectionPlan, item: _Ask):
        try:
            drawn, fails, decision = await _chart_one_async(llm, message, section.id, item, trace=trace)
            return section, item, drawn, fails, decision, None
        except Exception as exc:
            return section, item, None, None, None, exc

    # 图与图没有依赖。gather 在同一个事件循环里并发，不另开线程，也不占额外 worker。
    drawn_jobs = await asyncio.gather(*(draw_one(section, item) for section, item in jobs))
    made_for: dict[str, list[dict[str, Any]]] = {}
    for section, item, drawn, fails, decision, exc in drawn_jobs:
        if exc is not None:
            if classify(exc).name == "budget":
                raise exc
            _note_degraded(degraded, section.id, "report_charts", exc)
            chart_failures.append(str(exc).split("\n", 1)[0][:200])
            decisions.append(ChartDecision(
                dataset_id=item.id, section_id=section.id, question=item.question,
                role=chart_role(item.question, message), status="skipped",
                period=decision_period(item.question, message), reason="degraded", note=CHART_GAP,
            ))
            continue
        chart_failures.extend(fails or [])
        if drawn:
            fitted = fit_chart_axes(_assign_chart_ids(drawn[:1], used_chart_ids))
            made_for.setdefault(section.id, []).extend(fitted)
            first = fitted[0]
            decisions.append(replace(
                decision, status="drawn",
                chart_id=str(first.get("id") or ""),
                title=str(first.get("title") or ""),
                reason="", note="",
            ))
        else:
            decisions.append(decision)
    for section in planned:
        if not section.chart:
            continue
        made = made_for.get(section.id, [])
        charts_for[section.id] = made
        charts.extend(made)
    return charts, charts_for, chart_failures, decisions



def _first_failure(errors: BaseException) -> BaseException:
    """The first failure inside a required-step group. A plain exception is itself."""
    grouped = getattr(errors, "exceptions", None)
    if grouped:
        return grouped[0]
    return errors


_EMPTY_CHARTS = ([], {}, [], [])
_EMPTY_INSIGHTS = ({}, [], [])


async def _charts_and_insights_async(
    llm: Any, message: str, planned: list[SectionPlan], by_section: dict[str, list[_Ask]],
    query_results: list[dict[str, Any]], trace: _RunTrace | None = None,
    evidence_lines: str = "",
) -> tuple[
    list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[str],
    dict[str, list[dict[str, Any]]], list[str], list[str], list[ChartDecision],
    list[dict[str, str]],
]:
    """Draw and analyze together. One optional failure does not cancel the other."""
    insight_sections = [section for section in planned if section.id in _INSIGHT_SECTION_IDS]
    degraded: list[dict[str, str]] = []
    charts_res, insights_res = await asyncio.gather(
        _draw_charts_async(llm, message, planned, by_section, trace, degraded),
        _code_wizards_async(
            llm, insight_sections, query_results, trace=trace, degraded=degraded,
            evidence_lines=evidence_lines,
        ),
        return_exceptions=True,
    )
    chart_sections = [section.id for section in planned if section.chart]
    insight_ids = [section.id for section in insight_sections]
    charts_value, chart_rows = _degrade(
        charts_res, step="report_charts", sections=chart_sections, empty=_EMPTY_CHARTS,
    )
    insights_value, insight_rows = _degrade(
        insights_res, step="code_wizards", sections=insight_ids, empty=_EMPTY_INSIGHTS,
    )
    degraded.extend(chart_rows)
    degraded.extend(insight_rows)
    charts, charts_for, chart_failures, decisions = charts_value
    insights_by_section, insight_errors, insight_failures = insights_value
    return (
        charts, charts_for, chart_failures, insights_by_section,
        insight_errors, insight_failures, decisions, degraded,
    )



async def _chart_one_async(
    llm: Any, message: str, section_id: str, item: _Ask, trace: _RunTrace | None = None,
) -> tuple[list[dict[str, Any]], list[str], ChartDecision]:
    """一张查询一张图。模型调用在当前事件循环里等。"""
    role = chart_role(item.question, message)
    period = decision_period(item.question, message)
    pending = ChartDecision(
        dataset_id=item.id, section_id=section_id, question=item.question,
        role=role, status="skipped", period=period,
    )
    rows = item.result.full_rows if item.result.full_rows is not None else item.result.rows
    columns = item.result.columns or _column_names(rows)
    column_roles = dict(item.result.column_roles or {})
    if not item.result.ok:
        reason = "no_data"
        return [], [], replace(pending, reason=reason, note=skip_note(role, reason, period))
    reason = skip_reason(role, rows, columns)
    if reason:
        return [], [], replace(pending, reason=reason, note=skip_note(role, reason, period))
    blocked = binding_preflight(role, column_roles)
    if blocked == "no_column_roles":
        # 角色是取数层该带来的。这里空了是上游没传，不是这张图不该画。
        missing = replace(
            pending, status="error", reason=blocked, note=skip_note(role, blocked, period),
        )
        return [], [missing.note], missing
    if blocked == "bad_dimension":
        return [], [], replace(pending, reason=blocked, note=skip_note(role, blocked, period))
    if blocked:
        return [], [], replace(pending, reason="bad_dimension", note=blocked)
    shown = prompt_view(
        rows, columns=columns, row_count=item.result.row_count, truncated=item.result.truncated,
    )
    query_results = [{
        "id": item.id,
        "question": item.question,
        "column_roles": column_roles,
        **shown,
    }]
    raw = await _call_json_async(
        llm,
        model=model_calls.DEEPSEEK_FLASH,
        system=CHART_GENERATION_PROMPT.format(
            message=(message or "").strip()[:4000] or "（无文字）",
            query_results=json.dumps(query_results, ensure_ascii=False),
        ),
        messages=[{"role": "user", "content": chart_user_hint(role, message)}],
        schema=chart_schema(), temperature=0, trace=trace,
    )
    binding = parse_chart_binding(raw)
    if binding is None:
        return [], [], replace(pending, reason="no_chart", note="没有选出可用的列，未生成图表")
    error = binding_error(role, message, binding, columns, column_roles, rows)
    if error:
        return [], [], replace(pending, reason="bad_dimension", note=error)
    return [chart_from_rows(binding, rows)], [], pending


async def chart_for_query(
    db: Database, llm: Any, message: str, question: str, result: QueryResult, *,
    partnership_id: str, brand_id: str, distributor_id: str, session_id: str,
    run_id: str | None = None, step_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """One chart for a single chat question, from rows text2sql already fetched.

    The report draft draws charts per section; a lone "draw me a pie" never reaches it, so the data
    path calls this instead. Same chart prompt, schema, id and axis fitting as the draft.
    Returns ``(charts, failures)``; an empty ``charts`` means nothing was drawn and the caller must say so.
    """
    asked = [_Ask("chart", question, result)]
    _hydrate_full_rows(
        db, asked, partnership_id=partnership_id, brand_id=brand_id,
        distributor_id=distributor_id, session_id=session_id,
    )
    made, failures, decision = await _chart_one_async(
        llm, message, "chat", asked[0], trace=_RunTrace(db=db, run_id=run_id, step_id=step_id),
    )
    if not made and decision.note and not failures:
        failures = [decision.note]
    return fit_chart_axes(_assign_chart_ids(made, set())), failures


def _query_results(asked: list[_Ask], *, include_full: bool = False) -> list[dict[str, Any]]:
    """Every successful text2sql result on this draft. Later chapters can read earlier rows."""
    results = []
    for item in asked:
        if not item.result.ok or not item.result.rows:
            continue
        source_rows = item.result.full_rows if include_full and item.result.full_rows is not None else item.result.rows
        columns = item.result.columns or _column_names(source_rows)
        packet = {
            "id": item.id, "question": item.question,
        }
        if item.result.sql:
            packet["sql"] = item.result.sql
        if not include_full:
            packet.update(prompt_view(
                source_rows, columns=columns, row_count=item.result.row_count,
                truncated=item.result.truncated,
            ))
            results.append(packet)
            continue
        # Code consumers (analyze(datasets), charts) get every row the handle returns. The
        # `llm_*` fields keep what the query reported, for the prompt that describes the data.
        packet.update({
            "row_count": len(source_rows),
            "truncated": False,
            "columns": columns,
            "rows": source_rows,
            "llm_row_count": item.result.row_count,
            "llm_truncated": item.result.truncated,
        })
        results.append(packet)
    return results


def _column_names(rows: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in row:
            text = str(key)
            if text not in names:
                names.append(text)
    return names


def _dataset_catalog(query_results: list[dict[str, Any]]) -> str:
    """Which columns each successful query actually has. The repair step reads this."""
    lines = ["各次查询的列："]
    for index, item in enumerate(query_results):
        columns = item.get("columns") or _column_names(item.get("rows") or [])
        question = str(item.get("question") or "")
        lines.append(f"datasets[{index}] question={question} columns={columns}")
    return "\n".join(lines)


def _insights_for(section: SectionPlan, by_section: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Next period also cites performance and inventory. Risks only cites its flags."""
    if section.id == "risks":
        return list(by_section.get("risks") or [])
    sources = (section.id,) if section.id != "next" else (section.id, "performance", "inventory")
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sid in sources:
        for item in by_section.get(sid, []):
            key = json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged


def _prompt_query_results(query_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prompt_results = []
    for item in query_results:
        prompt_results.append({
            "id": item.get("id"), "question": item.get("question"),
            **prompt_view(
                item.get("rows") or [], columns=item.get("columns"),
                row_count=item.get("llm_row_count", item.get("row_count")),
                truncated=bool(item.get("llm_truncated", item.get("truncated"))),
            ),
        })
    return prompt_results


def _insight_section_block(sections: list[SectionPlan]) -> str:
    lines: list[str] = []
    for section in sections:
        lines.append(
            f"- `{section.id}` 「{section.title}」：{section.brief}\n"
            f"  questions: {json.dumps(section.questions, ensure_ascii=False)}"
        )
    return "\n".join(lines)




async def _run_snippet(snippet: str, query_results: list[dict[str, Any]]) -> dict[str, Any]:
    """跑生成出来的分析代码。这段是阻塞的，放到线程里，避免卡住事件循环。"""
    async with tool_limit():
        return await asyncio.to_thread(execute, str(snippet or ""), query_results)


async def _run_analyze_async(
    llm: Any, code: str, query_results: list[dict[str, Any]],
    trace: _RunTrace | None = None,
) -> tuple[list[dict[str, Any]], str | None, list[str]]:
    """和 _run_analyze 一样。执行代码在线程里，修代码的模型调用在当前循环里等。"""
    if not str(code or "").strip():
        return [], None, []

    async def run(snippet: str) -> tuple[bool, list[dict[str, Any]], str | None, str]:
        result = await _run_snippet(snippet, query_results)
        if result["error"]:
            return False, [], result["error"], _dataset_catalog(query_results)
        return True, result["insights"], None, ""

    insights, attempts = await with_reflection_async(
        llm, kind="code", first=str(code or ""), run=run, trace=trace,
    )
    return insights or [], None, [format_failures(attempts)] if attempts else []


def _with_evidence_lines(query_results: list[dict[str, Any]], evidence_lines: str = "") -> str:
    """查询结果后面附上编号。没传入时按这份结果现编，编号只来自行里的数。"""
    body = json.dumps(_prompt_query_results(query_results), ensure_ascii=False, default=str)
    lines = evidence_lines or build_numbers({"query_results": query_results})[1]
    if not lines:
        return body
    return body + "\n\n证据编号（只给取数结果里的数）：\n" + lines


async def _code_wizard_async(
    llm: Any, section: SectionPlan, query_results: list[dict[str, Any]],
    trace: _RunTrace | None = None, evidence_lines: str = "",
) -> tuple[list[dict[str, Any]], str | None, list[str]]:
    """只为一个章节写分析代码，并在当前循环里等模型和执行结果。"""
    if not query_results:
        return [], None, []
    try:
        raw = await _call_json_async(
            llm,
            model=model_calls.DEEPSEEK_FLASH,
            system=CODE_WIZARD_PROMPT.format(
                section_title=section.title,
                section_brief=section.brief,
                questions=json.dumps(section.questions, ensure_ascii=False),
                query_results=_with_evidence_lines(query_results, evidence_lines),
            ),
            messages=[{"role": "user", "content": "只为当前章节写 analyze(datasets)。"}],
            schema=code_wizard_schema(), temperature=0, trace=trace,
        )
    except Exception as err:
        if hands_off_to_worker(classify(err)):
            raise
        return [], str(err).split("\n", 1)[0][:200], []
    code = raw.get("code") if isinstance(raw, dict) else ""
    return await _run_analyze_async(llm, str(code or ""), query_results, trace=trace)


async def _code_wizards_async(
    llm: Any, sections: list[SectionPlan], query_results: list[dict[str, Any]],
    trace: _RunTrace | None = None, degraded: list[dict[str, str]] | None = None,
    evidence_lines: str = "",
) -> tuple[dict[str, list[dict[str, Any]]], list[str], list[str]]:
    """一次让模型写出四段分析代码，再分别执行。和画图共用同一个事件循环。"""
    by_section: dict[str, list[dict[str, Any]]] = {section.id: [] for section in sections}
    if not sections:
        return by_section, [], []
    if not query_results:
        return by_section, [], []
    try:
        raw = await _call_json_async(
            llm,
            model=model_calls.DEEPSEEK_FLASH,
            system=CODE_WIZARDS_PROMPT.format(
                sections=_insight_section_block(sections),
                query_results=_with_evidence_lines(query_results, evidence_lines),
            ),
            messages=[{"role": "user", "content": "为四个章节各写一段独立的 analyze(datasets)。"}],
            schema=code_wizards_schema(), temperature=0, trace=trace,
        )
    except Exception as err:
        if classify(err).name == "budget":
            raise
        message = str(err).split("\n", 1)[0][:200]
        for section in sections:
            _note_degraded(degraded, section.id, "code_wizards", err)
        return by_section, [f"{section.title}: {message}" for section in sections], []
    if not isinstance(raw, dict):
        raw = {}
    errors: list[str] = []
    failures: list[str] = []
    for section in sections:
        try:
            insights, err, fails = await _run_analyze_async(
                llm, str(raw.get(section.id) or ""), query_results, trace=trace,
            )
        except Exception as exc:
            if classify(exc).name == "budget":
                raise
            _note_degraded(degraded, section.id, "code_wizard", exc)
            errors.append(f"{section.title}: {exc}")
            continue
        by_section[section.id] = insights
        if err:
            errors.append(f"{section.title}: {err}")
        failures.extend(fails)
    return by_section, errors, failures



def _history(
    history: list[dict[str, Any]], folded_through: int, *,
    db: Database | None = None, run_id: str | None = None,
) -> list[dict[str, Any]]:
    return [
        {"role": turn.get("role"), "content": str(turn.get("content") or "")}
        for turn in prompt_turns(history, folded_through, db=db, run_id=run_id)
        if turn.get("role") in ("user", "assistant")
    ]


def _section_payload(
    section: SectionPlan, asked: list[_Ask], found: list[_Search], charts: list[dict[str, Any]],
    insights: list[dict[str, Any]], prior: str = "",
    chart_notes: list[dict[str, Any]] | None = None,
    evidence_lines: str = "",
) -> str:
    wanted = {query.casefold() for query in section.searches}
    rows = []
    for item in asked:
        view = llm_result_view(item.result)
        rows.append({
            "id": item.id, "question": item.question, "ok": item.result.ok,
            **view, "error": item.result.error,
        })
    payload = {"rows": rows, "insights": insights}
    web = [
        {"query": item.query, "ok": item.ok, "results": item.results if item.ok else [], "error": item.error}
        for item in found
        if item.query.casefold() in wanted
    ]
    drawn = [
        {
            "id": chart.get("id") or "",
            "title": chart.get("title") or "",
            "type": chart.get("type") or "",
        }
        for chart in charts
    ] if section.chart else []
    skipped = [
        {
            "role": note.get("role") or "",
            "reason": note.get("reason") or "",
            "period": note.get("period"),
            "note": note.get("note") or "",
        }
        for note in (chart_notes or [])
        if note.get("status") in ("skipped", "error")
    ] if section.chart else []
    if section.chart:
        chart_block = json.dumps({"drawn": drawn, "skipped": skipped}, ensure_ascii=False)
    else:
        chart_block = "（本节不用）"
    blocks = [
        f"=== 查询结果 ===\n{json.dumps(payload, ensure_ascii=False)}",
        f"=== 新闻 ===\n{json.dumps(web, ensure_ascii=False) if web else '（本节不用）'}",
        f"=== 图表 ===\n{chart_block}",
    ]
    if prior.strip():
        blocks.insert(0, f"=== 已写章节 ===\n{prior.strip()}")
    if evidence_lines.strip():
        blocks.append(f"## 数字编号表\n{evidence_lines.strip()}")
    return "\n\n".join(blocks)


def _read_section(raw: Any) -> tuple[str, list[str]]:
    if not isinstance(raw, dict):
        return "", []
    content = str(raw.get("content") or "").strip()
    points = [
        strip_annotations(str(item).strip())
        for item in raw.get("key_points") or []
        if str(item).strip()
    ]
    return content, points



async def _write_body_sections_async(
    llm: Any, message: str, history: list[dict[str, Any]], planned: list[SectionPlan],
    by_section: dict[str, list[_Ask]], found: list[_Search],
    charts_for: dict[str, list[dict[str, Any]]], insights_by_section: dict[str, list[dict[str, Any]]],
    *, remembered: str = "", folded_through: int = 0, trace: _RunTrace | None = None,
    chart_decisions: list[ChartDecision] | None = None,
    degraded: list[dict[str, str]] | None = None,
    evidence_lines: str = "",
) -> dict[str, str]:
    """四节正文一起写。摘要和风险等这些正文写完。"""
    sections = [section for section in planned if section.id not in {"summary", "risks"}]
    if not sections:
        return {}

    async def write_one(section: SectionPlan) -> tuple[str, str]:
        owned = charts_for.get(section.id, []) if section.chart else []
        notes = [
            item.as_dict() for item in chart_decisions or []
            if item.section_id == section.id
        ]
        content, _points = await _write_section_async(
            llm, message, history, section, _asks_for(section, by_section), found, owned,
            _insights_for(section, insights_by_section),
            remembered=remembered, folded_through=folded_through, trace=trace,
            chart_notes=notes, evidence_lines=evidence_lines,
        )
        content = finish_section(content, owned if section.chart else [])
        content = _append_gaps(content or "这一节没有写成。", _gap_lines(section.id, degraded or []))
        return section.id, content

    async def write_all() -> dict[str, str]:
        # required-step group: one body section failing cancels the others.
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(write_one(section)) for section in sections]
        except BaseException as errors:
            raise _first_failure(errors) from errors
        return dict(task.result() for task in tasks)

    return await write_all()



async def _write_section_async(
    llm: Any, message: str, history: list[dict[str, Any]], section: SectionPlan,
    asked: list[_Ask], found: list[_Search], charts: list[dict[str, Any]], insights: list[dict[str, Any]],
    *, remembered: str = "", folded_through: int = 0, prior: str = "", trace: _RunTrace | None = None,
    chart_notes: list[dict[str, Any]] | None = None, evidence_lines: str = "",
) -> tuple[str, list[str]]:
    """和 _write_section 同一段正文。模型调用在当前事件循环里等。"""
    messages = _history(
        history, folded_through,
        db=None if trace is None else trace.db,
        run_id=None if trace is None else trace.run_id,
    )
    messages.append({
        "role": "user",
        "content": _section_payload(
            section, asked, found, charts, insights, prior, chart_notes, evidence_lines,
        ),
    })
    try:
        raw = await _call_json_async(
            llm,
            model=model_calls.DEEPSEEK_FLASH,
            system=attach(WRITING_PROMPT.format(
                message=(message or "").strip()[:4000] or _FALLBACK,
                section_title=section.title,
                section_brief=section.brief,
            ), remembered),
            messages=messages,
            schema=section_schema(), temperature=0, trace=trace,
        )
    except Exception as exc:
        if hands_off_to_worker(classify(exc)):
            raise
        return "", []
    return _read_section(raw)



async def _write_summary_async(
    llm: Any, message: str, history: list[dict[str, Any]], body: str,
    *, remembered: str = "", folded_through: int = 0, trace: _RunTrace | None = None,
    evidence_lines: str = "",
) -> tuple[str, list[str]]:
    """和 _write_summary 同一段摘要。在已经跑着的事件循环里等模型。"""
    messages = _history(
        history, folded_through,
        db=None if trace is None else trace.db,
        run_id=None if trace is None else trace.run_id,
    )
    numbered = f"\n\n## 数字编号表\n{evidence_lines.strip()}" if evidence_lines.strip() else ""
    messages.append({"role": "user", "content": f"=== 已写章节 ===\n{body}{numbered}"})
    try:
        raw = await _call_json_async(
            llm,
            model=model_calls.DEEPSEEK_FLASH,
            system=attach(SUMMARY_PROMPT.format(
                message=(message or "").strip()[:4000] or _FALLBACK,
            ), remembered),
            messages=messages,
            schema=section_schema(), temperature=0, trace=trace,
        )
    except Exception as exc:
        if hands_off_to_worker(classify(exc)):
            raise
        return "", []
    return _read_section(raw)


def _body_for_summary(planned: list[SectionPlan], texts: dict[str, str]) -> str:
    parts: list[str] = []
    for index, section in enumerate(planned, start=1):
        if section.id == "summary":
            continue
        body = texts.get(section.id, "").strip()
        if not body:
            continue
        parts.append(f"## {index}. {section.title}\n\n{strip_chart_refs(body)}")
    return "\n\n".join(parts)


def _assemble(planned: list[SectionPlan], texts: dict[str, str]) -> str:
    parts: list[str] = []
    for index, section in enumerate(planned, start=1):
        body = texts.get(section.id, "").strip()
        if body:
            parts.append(f"## {index}. {section.title}\n\n{body}")
    return "\n\n".join(parts)


_CHART_REF = re.compile(r"\[([^\]\n]+)\]\((chart_[\w-]+)\)")
_SENTENCE = re.compile(r"[^。！？]+[。！？]?")
_TABLE_LINE = re.compile(r"^\s*\|")
_HEADING_LINE = re.compile(r"^#{1,6}\s+\S")
_BULLET_LINE = re.compile(r"^(?:[-*]|\d+[.)])\s+\S")
_LINK_LINE = re.compile(r"^\[[^\]\n]+\]\([^)\s]+\)\s*$")


def strip_chart_refs(text: str) -> str:
    """Drop chart placeholders, keeping the title words. Web links stay."""
    return _CHART_REF.sub(r"\1", text or "")


def shape_prose(text: str) -> str:
    """Break a wall of sentences into short paragraphs. Tables, lists, headings, and lone links stay put."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    blocks: list[str] = []
    prose: list[str] = []

    def flush() -> None:
        if not prose:
            return
        flat = "".join(part.strip() for part in prose)
        prose.clear()
        sentences = [item.strip() for item in _SENTENCE.findall(flat) if item.strip()]
        if not sentences:
            if flat:
                blocks.append(flat)
            return
        if len(sentences) <= 2:
            blocks.append("".join(sentences))
            return
        for index in range(0, len(sentences), 2):
            blocks.append("".join(sentences[index:index + 2]))

    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            flush()
            index += 1
            continue
        if _TABLE_LINE.match(line):
            flush()
            table = [line.rstrip()]
            index += 1
            while index < len(lines) and lines[index].strip() and _TABLE_LINE.match(lines[index]):
                table.append(lines[index].rstrip())
                index += 1
            blocks.append("\n".join(table))
            continue
        if _HEADING_LINE.match(stripped) or _LINK_LINE.match(stripped):
            flush()
            blocks.append(stripped)
            index += 1
            continue
        if _BULLET_LINE.match(stripped):
            flush()
            items = [stripped]
            index += 1
            while index < len(lines):
                nxt = lines[index].strip()
                if not nxt:
                    look = index + 1
                    while look < len(lines) and not lines[look].strip():
                        look += 1
                    if look < len(lines) and _BULLET_LINE.match(lines[look].strip()):
                        index = look
                        continue
                    break
                if not _BULLET_LINE.match(nxt):
                    break
                items.append(nxt)
                index += 1
            blocks.append("\n".join(items))
            continue
        prose.append(stripped)
        index += 1
    flush()
    return "\n\n".join(blocks)


def ensure_chart_cites(text: str, charts: list[dict[str, Any]]) -> str:
    """Put a chart the section never mentioned at the end of that section."""
    missing = [
        f"[{str(chart.get('title') or '').strip()}]({chart.get('id')})"
        for chart in charts
        if chart.get("id") and str(chart.get("title") or "").strip() and str(chart.get("id")) not in (text or "")
    ]
    body = (text or "").rstrip()
    if not missing:
        return body
    extra = "\n\n".join(missing)
    return f"{body}\n\n{extra}" if body else extra


def finish_section(text: str, charts: list[dict[str, Any]]) -> str:
    """Paragraph breaks, then a citation for any chart this section still omitted."""
    return ensure_chart_cites(shape_prose(text), charts)


def _assign_chart_ids(charts: list[dict[str, Any]], used: set[str]) -> list[dict[str, Any]]:
    assigned: list[dict[str, Any]] = []
    for chart in charts:
        cid = str(chart.get("id") or "")
        if not cid or cid in used:
            number = 1
            while f"chart_{number:03d}" in used:
                number += 1
            cid = f"chart_{number:03d}"
        used.add(cid)
        assigned.append({**chart, "id": cid})
    return assigned


def _fit_category_axes(option: dict[str, Any]) -> None:
    """Long product names need room. Short category labels are left as the model drew them."""

    def axes(key: str) -> list[dict[str, Any]]:
        raw = option.get(key)
        if isinstance(raw, dict):
            return [raw]
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return []

    long_x = False
    for axis in axes("xAxis"):
        data = axis.get("data")
        if axis.get("type") == "value" or not isinstance(data, list):
            continue
        if any(isinstance(item, str) and len(item) > 8 for item in data):
            long_x = True
            label = axis.get("axisLabel") if isinstance(axis.get("axisLabel"), dict) else {}
            label.setdefault("interval", 0)
            label.setdefault("rotate", 28)
            label.setdefault("hideOverlap", True)
            axis["axisLabel"] = label
    for axis in axes("yAxis"):
        data = axis.get("data")
        if not isinstance(data, list):
            continue
        if any(isinstance(item, str) and len(item) > 8 for item in data):
            label = axis.get("axisLabel") if isinstance(axis.get("axisLabel"), dict) else {}
            label.setdefault("interval", 0)
            label.setdefault("width", 140)
            label.setdefault("overflow", "break")
            axis["axisLabel"] = label
    if not long_x:
        return
    grid = option.get("grid") if isinstance(option.get("grid"), dict) else {}
    grid["containLabel"] = True
    if grid.get("bottom") in (None, "3%", "5%", 0):
        grid["bottom"] = "22%"
    option["grid"] = grid


def fit_chart_axes(charts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Long category labels need room. The names stay whatever the query and the chart model wrote."""
    fitted: list[dict[str, Any]] = []
    for chart in charts:
        option = chart.get("echarts_option")
        copied = json.loads(json.dumps(option)) if isinstance(option, dict) else option
        if isinstance(copied, dict):
            _fit_category_axes(copied)
        fitted.append({**chart, "echarts_option": copied})
    return fitted


def _section_heading_id(heading: str, planned: list[SectionPlan]) -> str | None:
    title = re.sub(r"^##\s+", "", heading).strip()
    title = re.sub(r"^\d+\.\s*", "", title)
    for section in planned:
        if title == section.title or title.endswith(section.title):
            return section.id
    return None


def place_charts_in_sections(
    report: str, planned: list[SectionPlan], charts_for: dict[str, list[dict[str, Any]]],
) -> str:
    """A chart stays in the section that owns it. A citation in another section becomes plain title text."""
    if not any(charts_for.values()):
        return report
    owned = {
        str(chart.get("id")): sid
        for sid, charts in charts_for.items()
        for chart in charts
        if chart.get("id")
    }

    def keep_owned(text: str, sid: str) -> str:
        def repl(match: re.Match[str]) -> str:
            if owned.get(match.group(2)) == sid:
                return match.group(0)
            return match.group(1)
        return _CHART_REF.sub(repl, text)

    rebuilt: list[str] = []
    for part in re.split(r"(?=^##\s+)", report or "", flags=re.M):
        if not part.strip():
            continue
        lines = part.split("\n", 1)
        heading = lines[0]
        body = lines[1] if len(lines) > 1 else ""
        if heading.startswith("##"):
            sid = _section_heading_id(heading, planned) or ""
            body = keep_owned(body, sid)
            body = ensure_chart_cites(body, charts_for.get(sid, []))
            rebuilt.append(heading + ("\n\n" + body.strip() if body.strip() else ""))
        else:
            rebuilt.append(keep_owned(part, "").strip())
    return "\n\n".join(part for part in rebuilt if part.strip())


def finish_report(
    report: str, planned: list[SectionPlan], charts_for: dict[str, list[dict[str, Any]]],
    degraded: list[dict[str, str]] | None = None,
) -> str:
    """The revise step can undo breaks and chart placement. Put them back on the final text."""
    placed = place_charts_in_sections(report, planned, charts_for)
    shaped = shape_prose(placed) or report
    restored = restore_degraded_notes(shaped, planned, degraded or []) or shaped
    return strip_annotations(restored)


def _numbered_evidence(
    asked: list[_Ask], insights_by_section: dict[str, list[dict[str, Any]]],
    found: list[_Search], charts: list[dict[str, Any]],
    chart_decisions: list[ChartDecision] | None = None,
) -> tuple[str, dict[str, Any], str]:
    """证据 JSON、E 编号、给模型看的编号表。新闻不参与编号。"""
    visible = _query_results(asked)
    core = {
        "query_results": visible,
        "insights": [
            {"section": sid, **item}
            for sid, items in insights_by_section.items()
            for item in items
        ],
        "charts": [
            {"id": chart.get("id") or "", "title": chart.get("title") or ""}
            for chart in charts
        ],
        "chart_status": [item.as_dict() for item in chart_decisions or []],
    }
    numbers, table = build_numbers(core)
    payload = {
        **core,
        "evidence_lines": table,
        "news": [
            {"query": item.query, "results": item.results if item.ok else []}
            for item in found
        ],
    }
    return json.dumps(payload, ensure_ascii=False, default=str), numbers, table


def _report_evidence(
    asked: list[_Ask], insights_by_section: dict[str, list[dict[str, Any]]],
    found: list[_Search], charts: list[dict[str, Any]],
    chart_decisions: list[ChartDecision] | None = None,
) -> str:
    """The facts the reviewer and the revising writer are allowed to use."""
    return _numbered_evidence(asked, insights_by_section, found, charts, chart_decisions)[0]


def review_schema() -> dict[str, Any]:
    return {
        "name": "report_review", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "chapters": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "section": {"type": "string", "enum": list(_REQUIRED_CHAPTERS)},
                        "score": {"type": "integer"},
                    },
                    "required": ["section", "score"],
                }},
                "risks_penalty": {"type": "integer"},
                "ok": {"type": "boolean"},
                "issues": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "section": {"type": "string"},
                        "issue_type": {
                            "type": "string",
                            "enum": ["hallucination", "logic", "exaggeration", "format", "incomplete"],
                        },
                        "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                        "description": {"type": "string"},
                        "suggestion": {"type": "string"},
                    },
                    "required": ["section", "issue_type", "severity", "description", "suggestion"],
                }},
            },
            "required": ["chapters", "risks_penalty", "ok", "issues"],
        },
    }


_SECTION_TITLE = {str(section["id"]): str(section["title"]) for section in SECTIONS}
_SECTION_ID = {title: sid for sid, title in _SECTION_TITLE.items()}


def revise_schema() -> dict[str, Any]:
    return {
        "name": "report_revise", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "sections": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "section": {"type": "string", "enum": list(_SECTION_TITLE)},
                        "content": {"type": "string"},
                    },
                    "required": ["section", "content"],
                }},
            },
            "required": ["sections"],
        },
    }


def _section_id(name: str) -> str | None:
    text = name.strip()
    if text in _SECTION_TITLE:
        return text
    return _SECTION_ID.get(text)


def split_report_sections(report: str) -> list[tuple[str, str, str]]:
    """Each part is ``(heading_line, title, body)``. Text before the first heading is title ''."""
    parts: list[tuple[str, str, str]] = []
    for chunk in re.split(r"(?=^##\s+)", report or "", flags=re.M):
        if not chunk.strip():
            continue
        lines = chunk.split("\n", 1)
        heading = lines[0]
        body = lines[1] if len(lines) > 1 else ""
        if heading.startswith("##"):
            title = re.sub(r"^##\s+", "", heading).strip()
            title = re.sub(r"^\d+\.\s*", "", title)
            parts.append((heading, title, body.strip("\n")))
        else:
            parts.append(("", "", chunk.strip("\n")))
    return parts


def replace_report_sections(report: str, updates: dict[str, str]) -> str:
    """Replace bodies keyed by section title. A report with no headings takes the first update."""
    wanted = {title.strip(): body for title, body in updates.items() if title.strip()}
    if not wanted:
        return report
    parts = split_report_sections(report)
    headed = [item for item in parts if item[0].startswith("##")]
    if not headed:
        return next(iter(wanted.values())).strip()
    rebuilt: list[str] = []
    seen: set[str] = set()
    for heading, title, body in parts:
        if heading.startswith("##") and title in wanted:
            body = wanted[title].strip()
            seen.add(title)
        if heading.startswith("##"):
            rebuilt.append(heading + ("\n\n" + body.strip() if body.strip() else ""))
        elif body.strip():
            rebuilt.append(body.strip())
    for title, body in wanted.items():
        if title in seen:
            continue
        if not body.strip():
            continue
        rebuilt.append(f"## {title}\n\n{body.strip()}")
    # Drop a chapter the reviser emptied (风险).
    kept: list[str] = []
    for block in rebuilt:
        heading = block.split("\n", 1)[0]
        title = re.sub(r"^##\s+", "", heading).strip()
        title = re.sub(r"^\d+\.\s*", "", title)
        if heading.startswith("##") and title in wanted and not wanted[title].strip():
            continue
        kept.append(block)
    return "\n\n".join(kept)


def _review_issues(raw: Any) -> list[dict[str, str]]:
    """Keep critical and major issues. Minor wording notes do not send the draft back."""
    if not isinstance(raw, dict):
        return []
    issues: list[dict[str, str]] = []
    for item in raw.get("issues") or []:
        if not isinstance(item, dict):
            continue
        section = str(item.get("section") or item.get("target_section") or "").strip()
        description = str(item.get("description") or item.get("problem") or "").strip()
        suggestion = str(item.get("suggestion") or "").strip()
        severity = str(item.get("severity") or "major").strip().lower()
        issue_type = str(item.get("issue_type") or "logic").strip().lower()
        if severity == "minor" or not section or not description:
            continue
        issues.append({
            "section": section,
            "issue_type": issue_type,
            "severity": severity,
            "description": description,
            "suggestion": suggestion,
        })
    return issues


def _chapter_points(value: Any) -> int:
    try:
        score = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(_CHAPTER_POINTS, score))


def _review_score(raw: Any) -> tuple[int | None, list[dict[str, int | str]]]:
    """Five required chapters, 20 points each. A bare score is only a fallback."""
    if not isinstance(raw, dict):
        return None, []
    found: dict[str, int] = {}
    for item in raw.get("chapters") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("section") or "").strip()
        if name in _REQUIRED_CHAPTERS:
            found[name] = _chapter_points(item.get("score"))
    if found:
        chapters = [{"section": name, "score": found.get(name, 0)} for name in _REQUIRED_CHAPTERS]
        try:
            penalty = int(raw.get("risks_penalty") or 0)
        except (TypeError, ValueError):
            penalty = 0
        penalty = max(0, min(_CHAPTER_POINTS, penalty))
        total = sum(int(item["score"]) for item in chapters) - penalty
        return max(0, min(100, total)), chapters
    if "score" not in raw:
        return None, []
    try:
        score = int(raw["score"])
    except (TypeError, ValueError):
        return None, []
    return max(0, min(100, score)), []



def _issue_key(item: dict[str, str]) -> str:
    """同一条硬检查用数字本身认。改过一次仍在，就不要再送进下一轮改写。"""
    description = str(item.get("description") or "")
    match = re.search(r"数字\s+([0-9][0-9,]*(?:\.\d+)?)", description)
    if match:
        return "number:" + match.group(1).replace(",", "")
    return "text:" + description.strip()


def _review_view(report: str, titles: list[str] | None) -> str:
    """终审只展开被改过的章节。没改的节留一句占位，避免打分模型把缺席当成没写。"""
    if not titles:
        return report
    wanted = {title.strip() for title in titles if title.strip()}
    parts: list[str] = []
    for heading, title, body in split_report_sections(report):
        if not title:
            continue
        if title in wanted:
            parts.append(f"{heading}\n\n{body}".strip())
        else:
            parts.append(f"{heading}\n\n（本节这次没有改，不审。）")
    return "\n\n".join(parts) or report


async def _review_report_async(
    llm: Any, *, message: str, report: str, evidence: str, previous_issues: str = "（无）",
    remembered: str = "", trace: _RunTrace | None = None, focused: bool = False,
) -> tuple[int | None, list[dict[str, str]], list[dict[str, int | str]], str | None]:
    """和 _review_report 同一套打分。在已经跑着的事件循环里等模型。"""
    try:
        raw = await _call_json_async(
            llm,
            model=model_calls.DEEPSEEK_FLASH,
            system=attach(REPORT_REVIEW_PROMPT.format(
                message=(message or "").strip()[:4000] or _FALLBACK,
                outline=outline_text(),
                report=report[:12000],
                evidence=evidence[:12000],
                previous_issues=previous_issues or "（无）",
            ), remembered),
            messages=[{"role": "user", "content": (
                "只审标出的章节。标成不审的章节保持原样，不要因为它没出现在正文里扣分。"
                if focused else "找出问题并给这整份报告打分。"
            )}],
            schema=review_schema(), temperature=0, trace=trace,
        )
    except Exception as err:
        if hands_off_to_worker(classify(err)):
            raise
        return None, [], [], str(err).split("\n", 1)[0][:200]
    score, chapters = _review_score(raw)
    if score is None:
        return None, [], [], "审核没有给出分数"
    return score, _review_issues(raw), chapters, None



async def _review_rounds_async(
    llm: Any, *, message: str, report: str, evidence: str, remembered: str = "",
    planned: list[SectionPlan] | None = None, charts_for: dict[str, list[dict[str, Any]]] | None = None,
    by_section: dict[str, list[_Ask]] | None = None,
    trace: _RunTrace | None = None,
    numbers: dict[str, Any] | None = None,
) -> tuple[str, int | None, str | None]:
    """和 _review_rounds 同一套审核。在已经跑着的事件循环里等模型。"""
    report = strip_budget_errors(report)
    if planned is not None:
        report = place_charts_in_sections(report, planned, charts_for or {})
    blocked: set[str] = set()
    gates = hard_issues(report, message=message, evidence=evidence, numbers=numbers)
    if gates:
        # 硬检查只改写一次。同一条再出现就留在 blocked，不再进后面的改写。
        report = await _revise_report_async(
            llm, message=message, report=report, score=0, chapters=[], issues=gates,
            evidence=evidence, remembered=remembered, planned=planned, by_section=by_section,
            trace=trace,
        ) or report
        report = strip_budget_errors(report)
        blocked = {_issue_key(item) for item in gates}
        blocked.update(_issue_key(item) for item in hard_issues(
            report, message=message, evidence=evidence, numbers=numbers,
        ))
    report = strip_annotations(report)
    score: int | None = None
    error: str | None = None
    previous = "（无）"
    focus: list[str] | None = None
    best_report = report
    best_score: int | None = None

    def open_issues(found: list[dict[str, str]]) -> list[dict[str, str]]:
        return [item for item in found if _issue_key(item) not in blocked]

    def note_score(text: str, points: int | None) -> tuple[str, int | None, bool]:
        """记下历史最高分。新一轮更低就退回那一版，不再沿用改差的正文。"""
        nonlocal best_report, best_score
        if points is None:
            if best_score is None:
                return text, points, False
            return best_report, best_score, False
        if best_score is None or points >= best_score:
            best_report, best_score = text, points
            return text, points, False
        return best_report, best_score, True

    for round_index in range(1, MAX_REVIEW_ROUNDS + 1):
        score, issues, chapters, error = await _review_report_async(
            llm, message=message, report=_review_view(report, focus), evidence=evidence,
            previous_issues=previous, remembered=remembered,
            trace=trace, focused=focus is not None,
        )
        issues = open_issues(issues)
        if score is not None and issues and score >= PASS_SCORE:
            score = PASS_SCORE - 1
        kept, kept_score, regressed = note_score(report, score)
        if error or score is None or regressed:
            return kept, kept_score, error
        if kept_score is not None and (kept_score >= PASS_SCORE or not issues):
            return kept, kept_score, error
        focus = [str(item.get("section") or "") for item in issues if item.get("section")]
        revised = await _revise_report_async(
            llm, message=message, report=report, score=score, chapters=chapters, issues=issues,
            evidence=evidence, remembered=remembered, planned=planned, by_section=by_section,
            trace=trace,
        )
        if not revised.strip():
            return kept, kept_score, error
        revised_text = strip_budget_errors(revised.strip())
        fresh = [
            item for item in hard_issues(
                revised_text, message=message, evidence=evidence, numbers=numbers,
            )
            if item.get("issue_type") == "hallucination" and _issue_key(item) not in blocked
        ]
        if fresh:
            return kept, kept_score, error
        report = strip_annotations(revised_text)
        previous = json.dumps(issues, ensure_ascii=False)
        if round_index == MAX_REVIEW_ROUNDS:
            break
    score, issues, _, error = await _review_report_async(
        llm, message=message, report=_review_view(report, focus), evidence=evidence,
        previous_issues=previous, remembered=remembered,
        trace=trace, focused=focus is not None,
    )
    if score is not None and issues and score >= PASS_SCORE:
        score = PASS_SCORE - 1
    kept, kept_score, _regressed = note_score(report, score)
    return kept, kept_score, error


def _revise_titles(issues: list[dict[str, str]]) -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    for item in issues:
        title = str(item.get("section") or "").strip()
        if not title or title in seen:
            continue
        seen.add(title)
        titles.append(title)
    return titles


def _revise_ids(issues: list[dict[str, str]]) -> list[str]:
    ids: list[str] = []
    for title in _revise_titles(issues):
        sid = _section_id(title)
        if sid and sid not in ids:
            ids.append(sid)
    return ids


def _revise_instruction(issues: list[dict[str, str]]) -> str:
    titles = _revise_titles(issues)
    if not titles:
        return "把审核意见点到的章节一次全部改完。只返回点名的章节，不要回传整份报告。"
    ids = _revise_ids(issues)
    if len(ids) == len(titles):
        named = "、".join(f"{title}（{sid}）" for title, sid in zip(titles, ids, strict=True))
    else:
        named = "、".join(titles)
    return (
        f"一次改完这些章节，不要只改一节：{named}。"
        "section 用括号里的 id。只返回这些章节，不要回传整份报告。"
    )


_REVISE_BODY = 4_000
_NEIGHBOR_CLIP = 500


def _evidence_object(evidence: str) -> dict[str, Any]:
    try:
        raw = json.loads(evidence) if evidence else {}
    except json.JSONDecodeError:
        return {}
    return raw if isinstance(raw, dict) else {}


def _report_bodies(report: str) -> dict[str, str]:
    return {title: body for _heading, title, body in split_report_sections(report) if title}


def _clip_text(text: str, limit: int) -> str:
    body = (text or "").strip()
    if len(body) <= limit:
        return body
    return body[:limit] + "…"


def _ask_packet(item: _Ask) -> dict[str, Any]:
    packet: dict[str, Any] = {
        "id": item.id,
        "question": item.question,
        "ok": item.result.ok,
        **llm_result_view(item.result),
        "error": item.result.error,
    }
    if item.result.sql:
        packet["sql"] = item.result.sql
    return packet


def _questions_for(section: SectionPlan, planned: list[SectionPlan]) -> set[str]:
    questions = {question.casefold() for question in section.questions}
    if section.id in {"next", "risks"}:
        for other in planned:
            if other.id in {"performance", "inventory"}:
                questions.update(question.casefold() for question in other.questions)
    return questions


def _chapter_rows(
    section: SectionPlan | None,
    planned: list[SectionPlan],
    by_section: dict[str, list[_Ask]] | None,
    evidence: dict[str, Any],
) -> list[dict[str, Any]]:
    """本章当初用的查询。下一周期和风险沿用业绩、库存的结果，和撰写时一样。"""
    if section is not None and by_section is not None:
        return [_ask_packet(item) for item in _asks_for(section, by_section)]
    results = evidence.get("query_results") if isinstance(evidence.get("query_results"), list) else []
    if section is None:
        return []
    questions = _questions_for(section, planned)
    picked: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or "").casefold()
        qid = str(item.get("id") or "")
        if question in questions or (section.id == "metrics" and qid.startswith("m")):
            picked.append(item)
    return picked


def _chapter_insights(section: SectionPlan | None, evidence: dict[str, Any]) -> list[dict[str, Any]]:
    insights = evidence.get("insights") if isinstance(evidence.get("insights"), list) else []
    if section is None:
        return []
    wanted = {section.id}
    if section.id in {"next", "risks"}:
        wanted.update({"performance", "inventory"})
    return [
        item for item in insights
        if isinstance(item, dict) and str(item.get("section") or "") in wanted
    ]


def _chapter_news(section: SectionPlan | None, evidence: dict[str, Any]) -> list[dict[str, Any]]:
    news = evidence.get("news") if isinstance(evidence.get("news"), list) else []
    if section is None or not section.searches:
        return []
    wanted = {query.casefold() for query in section.searches}
    return [
        item for item in news
        if isinstance(item, dict) and str(item.get("query") or "").casefold() in wanted
    ]


def _chapter_charts(section: SectionPlan | None, evidence: dict[str, Any]) -> list[dict[str, Any]]:
    status = evidence.get("chart_status") if isinstance(evidence.get("chart_status"), list) else []
    if section is None:
        return []
    return [
        item for item in status
        if isinstance(item, dict) and str(item.get("section_id") or "") == section.id
    ]


def revise_materials(
    report: str,
    issues: list[dict[str, str]],
    *,
    planned: list[SectionPlan] | None = None,
    by_section: dict[str, list[_Ask]] | None = None,
    evidence: str = "",
) -> str:
    """改写看到的本章数据和相邻章节。数字只能来自这些材料。"""
    titles = _revise_titles(issues)
    revising = set(titles)
    facts = _evidence_object(evidence)
    by_title = {section.title: section for section in planned or []}
    order = [section.title for section in planned] if planned else [
        title for title in _report_bodies(report)
    ]
    bodies = _report_bodies(report)
    blocks = [
        "数字必须能回到「本章数据」、查询结果、洞察，或各章节里已经写出的数字。"
        "这些数字可以直接写；由它们加总、作差、算占比或完成度得到的数也可以写，即使合计数本身没有单独出现。"
        "不许新造材料里没有、也无法由这些数字算出来的金额、销量、库存或完成度。"
        "相邻章节只对照口径，可以用它们的数字做合计，不要把句子抄过来，也不要改它们。",
    ]
    if not titles:
        return "\n".join(blocks)
    for index, title in enumerate(order):
        if title not in revising:
            continue
        section = by_title.get(title)
        rows = _chapter_rows(section, planned or [], by_section, facts)
        if rows:
            data = json.dumps(rows, ensure_ascii=False, default=str)
        elif facts.get("query_results"):
            data = "（这一节没有单独拆开的查询。数字以系统提示里的全部查询结果和已写章节为准，合计数可以由这些数字算出，不许新造。）"
        else:
            data = "（本章没有查询结果。不要补无法从已有数字算出的数。）"
        insights = _chapter_insights(section, facts)
        news = _chapter_news(section, facts)
        charts = _chapter_charts(section, facts)
        neighbors: list[str] = []
        for offset in (-1, 1):
            slot = index + offset
            if slot < 0 or slot >= len(order):
                continue
            other = order[slot]
            clip = _clip_text(bodies.get(other, ""), _NEIGHBOR_CLIP)
            if not clip:
                continue
            note = "（本轮也会改，这里是改前正文，只对照数字）" if other in revising else ""
            neighbors.append(f"- {other}{note}：{clip}")
        parts = [
            f"=== {title} ===",
            f"原文：\n{_clip_text(bodies.get(title, ''), _REVISE_BODY) or '（这一节还没有正文）'}",
            f"本章数据：\n{data}",
            "本章洞察：\n" + (json.dumps(insights, ensure_ascii=False, default=str) if insights else "（无）"),
            "本章新闻：\n" + (json.dumps(news, ensure_ascii=False, default=str) if news else "（无）"),
            "本章图表：\n" + (json.dumps(charts, ensure_ascii=False, default=str) if charts else "（无）"),
            "相邻章节（只对照，不要改写）：\n" + ("\n".join(neighbors) if neighbors else "（无）"),
        ]
        blocks.append("\n\n".join(parts))
    return "\n\n".join(blocks)


async def _revise_report_async(
    llm: Any, *, message: str, report: str, score: int, chapters: list[dict[str, int | str]],
    issues: list[dict[str, str]], evidence: str, remembered: str = "",
    planned: list[SectionPlan] | None = None,
    by_section: dict[str, list[_Ask]] | None = None,
    trace: _RunTrace | None = None,
) -> str:
    """按审核意见改被点名的章节。模型是 DeepSeek，活动条写章节名。"""
    titles = _revise_titles(issues)
    user = _revise_instruction(issues) + "\n\n" + revise_materials(
        report, issues, planned=planned, by_section=by_section, evidence=evidence,
    )
    try:
        with bind_activity_sections(titles):
            raw = await _call_json_async(
                llm,
                model=model_calls.DEEPSEEK_FLASH,
                system=attach(REPORT_REVISE_PROMPT.format(
                    message=(message or "").strip()[:4000] or _FALLBACK,
                    report=report[:12000],
                    score=score,
                    chapters=json.dumps(chapters, ensure_ascii=False),
                    issues=json.dumps(issues, ensure_ascii=False),
                    evidence=evidence[:12000],
                ), remembered),
                messages=[{"role": "user", "content": user}],
                schema=revise_schema(), temperature=0, trace=trace,
            )
    except Exception as exc:
        if hands_off_to_worker(classify(exc)):
            raise
        return ""
    return _apply_revise(report, raw, allowed=_revise_ids(issues))


def _apply_revise(report: str, raw: Any, *, allowed: set[str] | list[str] | None = None) -> str:
    """按章节 id 合并。只替换这次点名的章节，不采用模型回传的整份报告。"""
    if not isinstance(raw, dict):
        return ""
    named = None if allowed is None else set(allowed)
    updates: dict[str, str] = {}
    for item in raw.get("sections") or []:
        if not isinstance(item, dict):
            continue
        sid = _section_id(str(item.get("section") or ""))
        if sid is None or (named is not None and sid not in named):
            continue
        title = _SECTION_TITLE.get(sid)
        if not title:
            continue
        updates[title] = str(item.get("content") or "")
    if not updates:
        return ""
    return replace_report_sections(report, updates)


def _notes(found: list[_Search]) -> list[str]:
    notes: list[str] = []
    for item in found:
        if not item.ok:
            continue
        for row in item.results:
            title = row.get("title") or ""
            if title and title not in notes:
                notes.append(title)
            if len(notes) >= 4:
                return notes
    return notes


def _warnings(asked: list[_Ask], found: list[_Search]) -> list[str]:
    warnings: list[str] = []
    for item in asked:
        if item.result.ok:
            continue
        detail = item.result.error or "query failed"
        warnings.append(f'No figures for "{item.question[:80]}": {detail[:160]}')
    for item in found:
        if not item.ok:
            warnings.append(f'Web search failed ("{item.query[:80]}"): {item.error or "search failed"}')
    return warnings


def _mark(asked: list[_Ask]) -> dict[str, Any] | None:
    chosen = next((item for item in asked if item.result.ok and item.result.log_id), None)
    if chosen is None:
        chosen = next((item for item in asked if item.result.log_id), None)
    if chosen is None or not chosen.result.log_id:
        return None
    result = chosen.result
    error = result.error or (
        "query result is missing required columns: " + ", ".join(result.missing_columns)
        if result.missing_columns else None
    )
    return {
        "ok": result.ok and not result.missing_columns,
        "row_count": result.row_count, "columns": result.columns,
        "missing_columns": result.missing_columns, "truncated": result.truncated,
        "rows_handle": result.log_id, "error": error, "log_id": result.log_id,
    }


def series_payload(asked: list[_Ask]) -> list[dict[str, Any]]:
    """Rows from this draft, kept on the message."""
    return [
        {"id": item.id, "question": item.question, "rows": item.result.rows}
        for item in asked
        if item.result.ok and item.result.rows
    ]

