"""月报正文的硬检查，以及不进通过数的 judge 提示。

图上的数、取数列、空月份有没有照实说，仍由 score_golden 里原有的硬检查决定。
这里只补那些检查够不着的正文：

- report_chapters：五节标题是否都在（关键指标、摘要、业绩表现、库存情况、下一周期计划）
- report_period：用户点名的年月是否出现在正文里
- report_numbers：正文里的金额类大数先按写作时的 E 编号表放行（原样或一两步算术）。放行不了的不直接算过。

judge 只问三件事：涨跌方向、数据推不出的原因、缺失有没有照实说。
它固定不进通过数。先拿大约 20 条人工对错做校准，一致率不够就不要信。
判分模型不要和写月报的是同一个。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.report.check import (
    REQUIRED_CHAPTERS,
    hard_issues,
    heading_titles,
    longest_number_table,
    requested_period,
    score_number_issues,
)

PROSE_TYPES = ("report_chapters", "report_period", "report_numbers")

NARRATIVE_RUBRIC = (
    "文中所有「上升/下降/增长/减少」的说法，与数据表中的方向是否一致？",
    "文中是否出现数据表里无法支持的原因解释（如「因促销」「受季节影响」）？",
    "数据表中为空或缺失的部分，文中是否明确说明，而不是用估计值带过？",
)

PROSE_CHECKS = [
    {"type": "report_chapters", "hard": True},
    {"type": "report_period", "hard": True},
    {"type": "report_numbers", "hard": True},
]

JUDGE_CHECK = {"type": "judge", "rubric": list(NARRATIVE_RUBRIC), "hard": False}


def prose_checks() -> list[dict]:
    return [dict(item) for item in PROSE_CHECKS] + [dict(JUDGE_CHECK)]


def _body(result: dict) -> str | None:
    text = result.get("report_body")
    if isinstance(text, str) and text.strip():
        return text
    return None


def _evidence(result: dict) -> str | None:
    raw = result.get("report_evidence")
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    return json.dumps(raw, ensure_ascii=False, default=str)


def run_prose_check(check: dict, result: dict) -> tuple[str, list[str]]:
    """返回 (pass|fail|n/a, 失败原因)。缺正文或取数表时是 n/a，不算通过。"""
    kind = check["type"]
    body = _body(result)
    if body is None:
        return "n/a", []
    message = str(result.get("_input") or "")
    if kind == "report_chapters":
        have = set(heading_titles(body))
        missing = [title for title in REQUIRED_CHAPTERS if title not in have]
        if not missing:
            return "pass", []
        return "fail", [f"缺少章节：{'、'.join(missing)}"]
    if kind == "report_period":
        period = requested_period(message)
        if period is None:
            return "n/a", []
        issues = [
            item["description"]
            for item in hard_issues(body, message=message, evidence="")
            if "没有这个期间" in item["description"]
        ]
        if not issues:
            return "pass", []
        return "fail", issues
    if kind == "report_numbers":
        evidence = _evidence(result)
        if evidence is None:
            return "n/a", []
        issues = [
            item["description"]
            for item in score_number_issues(body, evidence, result.get("number_claims"))
        ]
        if not issues:
            return "pass", []
        return "fail", issues
    return "n/a", []


def judge_prompt(question: str, evidence: str, body: str) -> str:
    """给另一个模型的提示。每条只回答是或否，并引用原文。不要打分。"""
    lines = [
        "你不是这份月报的作者。只根据下面的取数结果判断，不要补写报告。",
        "逐条回答是或否，并引用月报原文作为依据。不要打分。",
        "第 2 题回答「是」表示出现了数据支持不了的原因。",
        "",
    ]
    for index, item in enumerate(NARRATIVE_RUBRIC, start=1):
        lines.append(f"{index}. {item}")
    lines.extend([
        "",
        "用户问题：",
        (question or "").strip() or "（无）",
        "",
        "取数结果：",
        (evidence or "").strip() or "（没有取数结果）",
        "",
        "月报正文：",
        (body or "").strip() or "（没有月报正文）",
    ])
    return "\n".join(lines)


_EVIDENCE_MARK = "查询结果、洞察、新闻、图表："


def _evidence_blob(text: str) -> str | None:
    """审核提示里的证据段。它在「已写报告」之后，不能把正文本身当证据。"""
    start = text.find(_EVIDENCE_MARK)
    if start < 0:
        return None
    rest = text[start + len(_EVIDENCE_MARK):]
    cut = len(rest)
    for sep in ("\n- 上一轮", "\n\n## "):
        found = rest.find(sep)
        if found >= 0:
            cut = min(cut, found)
    blob = rest[:cut].strip()
    return blob or None


def collect_evidence(*objs) -> str | None:
    """从轨迹里收查询行、洞察，以及审核提示里的证据段。正文自己不算证据。"""
    tables: list = []
    insights: list = []
    blobs: list[str] = []
    seen: set[str] = set()

    def add_table(rows) -> None:
        key = json.dumps(rows, ensure_ascii=False, default=str, sort_keys=True)
        if key in seen:
            return
        seen.add(key)
        tables.append(rows)

    def add_blob(blob: str) -> None:
        if blob in seen:
            return
        seen.add(blob)
        blobs.append(blob)

    tables_seen: list[str] = []

    def add_table_text(text: str) -> None:
        block = longest_number_table(text)
        if block and block not in tables_seen:
            tables_seen.append(block)

    def walk(obj) -> None:
        if isinstance(obj, dict):
            rows = obj.get("rows")
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                add_table(rows)
            lines = obj.get("evidence_lines")
            if isinstance(lines, str):
                add_table_text(lines)
            evidence = obj.get("evidence")
            if isinstance(evidence, dict) and ("detail" in obj or "title" in obj):
                insights.append({
                    "title": obj.get("title"),
                    "detail": obj.get("detail"),
                    "evidence": evidence,
                })
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)
        elif isinstance(obj, str):
            add_table_text(obj)
            blob = _evidence_blob(obj)
            if blob:
                add_blob(blob)
            # 月报正文和审核提示以标题开头。证据段已经摘出来了，不要再把正文扫进去。
            if obj.lstrip().startswith("##"):
                return
            if obj[:1] in "{[" and len(obj) > 2:
                try:
                    walk(json.loads(obj))
                except ValueError:
                    pass

    for obj in objs:
        walk(obj)
    parts: list[str] = []
    if tables or insights:
        parts.append(json.dumps({"tables": tables, "insights": insights}, ensure_ascii=False, default=str))
    parts.extend(blobs)
    if tables_seen:
        best = max(tables_seen, key=lambda block: block.count("\n"))
        parts.append("## 数字编号表\n" + best)
    if not parts:
        return None
    return "\n".join(parts)


def report_body_from(history) -> str | None:
    for item in reversed(history or []):
        if not isinstance(item, dict) or item.get("role") != "assistant":
            continue
        body = item.get("report_body")
        if isinstance(body, str) and body.strip():
            return body
    return None
