"""Deterministic gates on a report draft, run before the LLM reviewer.

These catch leftovers the writer should never have emitted: a budget error
code, a private number that is not in the evidence JSON, a requested calendar
period that never appears, or a required chapter heading that is missing.
Numbers are compared as values after rounding to the decimals written in the
draft. Only grouped amounts, two-or-more decimal places, and integers of five
digits or more are checked. The issue is filed under the heading that contains
the number.
Chart citations are applied in ``turn.place_charts_in_sections``; this module
only reports what still looks wrong after that.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from ..services.run_names import EntryErrorCode

_REQUIRED_TITLES = ("关键指标", "摘要", "业绩表现", "库存情况", "下一周期计划")
_HEADING = re.compile(r"^##\s+(?:\d+\.\s+)?(.+)$", re.M)
_PERIOD = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月")
_ISO_PERIOD = re.compile(r"(20\d{2})-(\d{1,2})")
# 正文只查金额类大数：千分位、至少两位小数、五位及以上整数。
# 183 箱、8.5 天、51.7%、80.4%、332.1% 不在这张网里，不能当成「所有数字都核过」。
_NUMBER = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d{2,}|\d{5,})(?![\d])")
# 证据侧要把 1533 这种四位整数也抽出来，否则正文的 1,533 永远对不上。
_EVIDENCE_NUMBER = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+)(?![\d])")
_YEAR = re.compile(r"^20\d{2}$")
_HEADING_INDEX = re.compile(r"^\d+\.\s*")
_BUDGET = re.compile(re.escape(EntryErrorCode.COST_BUDGET_EXCEEDED))


def strip_budget_errors(text: str) -> str:
    cleaned = _BUDGET.sub("", text or "")
    return re.sub(r"[ \t]+\n", "\n", cleaned).strip()


def requested_period(message: str) -> tuple[int, int] | None:
    match = _PERIOD.search(message or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _period_strings(year: int, month: int) -> tuple[str, ...]:
    return (
        f"{year}年{month}月",
        f"{year}年{month:02d}月",
        f"{year}-{month:02d}",
        f"{year}-{month}",
    )


def _parse_number(raw: str) -> tuple[Decimal, int] | None:
    text = raw.replace(",", "")
    if _YEAR.match(text):
        return None
    places = len(text.split(".", 1)[1]) if "." in text else 0
    try:
        return Decimal(text), places
    except InvalidOperation:
        return None


def _evidence_values(evidence: str) -> list[Decimal]:
    values: list[Decimal] = []
    for raw in _EVIDENCE_NUMBER.findall(evidence or ""):
        parsed = _parse_number(raw)
        if parsed is not None:
            values.append(parsed[0])
    return values


def _same_number(written: str, evidence_values: list[Decimal]) -> bool:
    """按正文的小数位四舍五入后再比。8,161.80 对得上 8161.800000000001。"""
    parsed = _parse_number(written)
    if parsed is None:
        return True
    body, places = parsed
    quantum = Decimal("1") if places == 0 else Decimal("0.1") ** places
    target = body.quantize(quantum, rounding=ROUND_HALF_UP)
    return any(item.quantize(quantum, rounding=ROUND_HALF_UP) == target for item in evidence_values)


def _section_bodies(text: str) -> list[tuple[str, str]]:
    """按标题切开。数字记在它实际出现的那一节，不再一律写成业绩表现。"""
    matches = list(_HEADING.finditer(text))
    if not matches:
        return [("摘要", text)]
    parts: list[tuple[str, str]] = []
    if matches[0].start() > 0:
        parts.append(("摘要", text[: matches[0].start()]))
    for index, match in enumerate(matches):
        title = _HEADING_INDEX.sub("", match.group(1).strip())
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        parts.append((title or "摘要", text[match.end() : end]))
    return parts


def heading_titles(report: str) -> list[str]:
    titles: list[str] = []
    for match in _HEADING.finditer(report or ""):
        title = match.group(1).strip()
        if title:
            titles.append(title)
    return titles


def hard_issues(
    report: str,
    *,
    message: str = "",
    evidence: str = "",
) -> list[dict[str, str]]:
    """Issues the LLM reviewer does not need to rediscover."""
    issues: list[dict[str, str]] = []
    text = report or ""
    if _BUDGET.search(text):
        issues.append({
            "section": "摘要",
            "issue_type": "format",
            "severity": "major",
            "description": "正文里出现了内部错误码 COST_BUDGET_EXCEEDED",
            "suggestion": "删掉错误码，改成这一节缺了什么",
        })
    present = heading_titles(text)
    if present:
        have = set(present)
        for title in _REQUIRED_TITLES:
            if title not in have:
                issues.append({
                    "section": title,
                    "issue_type": "incomplete",
                    "severity": "major",
                    "description": f"缺少「{title}」这一节",
                    "suggestion": f"按大纲补上{title}，缺数据就写缺了什么",
                })
    period = requested_period(message)
    if period is not None and not any(token in text for token in _period_strings(*period)):
        year, month = period
        issues.append({
            "section": "关键指标",
            "issue_type": "logic",
            "severity": "major",
            "description": f"用户要的是{year}年{month}月，正文里没有这个期间",
            "suggestion": f"各节按{year}年{month}月来写，不要换成别的月份",
        })
    allowed = _evidence_values(evidence)
    if allowed:
        seen: set[tuple[str, str]] = set()
        for section, body in _section_bodies(text):
            for raw in _NUMBER.findall(body):
                key = raw.replace(",", "")
                if _YEAR.match(key) or (section, key) in seen or _same_number(raw, allowed):
                    continue
                seen.add((section, key))
                issues.append({
                    "section": section,
                    "issue_type": "hallucination",
                    "severity": "critical",
                    "description": f"数字 {raw} 在查询结果和洞察里找不到",
                    "suggestion": "删掉这个数字，或改成证据里有的口径",
                })
    return issues


def apply_hard_fixes(report: str) -> str:
    """Code-only cleanup. Chart placement stays in ``turn``; this only strips leak."""
    return strip_budget_errors(report)
