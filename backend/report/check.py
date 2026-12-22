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

import ast
import json
import operator
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from ..services.run_names import EntryErrorCode

_REQUIRED_TITLES = ("关键指标", "摘要", "业绩表现", "库存情况", "下一周期计划")
# 回归评分和生成时用同一份章节名单。「问题与风险」有标记才写，不在这里。
REQUIRED_CHAPTERS = _REQUIRED_TITLES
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


_ANNOT = re.compile(r"\[\[\s*([\d,]+(?:\.\d+)?%?)\s*=\s*([^\[\]]+?)\s*\]\]")
_CONSTS = {Decimal(1), Decimal(100), Decimal(1000), Decimal(10000)}
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_MAX_NODES = 40
_NORMALIZE = str.maketrans({"×": "*", "÷": "/", "（": "(", "）": ")", "，": ",", "−": "-", "－": "-"})
_NUMERIC_STR = re.compile(r"^-?\d+(?:\.\d+)?$")
_SKIP_KEYS = frozenset({"news", "id", "sql", "url"})


def _evidence_values(evidence: str) -> list[Decimal]:
    """没传编号表时，沿用整段证据字符串里的数值。"""
    values: list[Decimal] = []
    for raw in _EVIDENCE_NUMBER.findall(evidence or ""):
        parsed = _parse_number(raw)
        if parsed is not None:
            values.append(parsed[0])
    return values


def _eval_expr(expr: str, numbers: dict[str, Decimal]) -> Decimal:
    tree = ast.parse(expr.translate(_NORMALIZE).strip(), mode="eval")
    if sum(1 for _ in ast.walk(tree)) > _MAX_NODES:
        raise ValueError("表达式过长")

    def walk(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            value = Decimal(str(node.value))
            if value not in _CONSTS:
                raise ValueError(f"不允许的常数 {node.value}")
            return value
        if isinstance(node, ast.Name):
            if node.id not in numbers:
                raise ValueError(f"编号表里没有 {node.id}")
            return numbers[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -walk(node.operand)
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("sum", "abs") and not node.keywords and node.args
        ):
            args = [walk(arg) for arg in node.args]
            if node.func.id == "abs":
                if len(args) != 1:
                    raise ValueError("abs 只接受一个参数")
                return abs(args[0])
            return sum(args, Decimal(0))
        raise ValueError("不支持的写法")

    return walk(tree)


def _annotation_problems(body: str, numbers: dict[str, Decimal]) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    for stated, expr in _ANNOT.findall(body):
        try:
            value = _eval_expr(expr, numbers)
        except Exception as exc:
            problems.append((stated, f"表达式 {expr} 无法计算：{exc}"))
            continue
        if not _same_number(stated.replace("%", ""), [value]):
            shown = value.quantize(Decimal("0.01"))
            problems.append((stated, f"表达式 {expr} 的结果是 {shown}，和写的 {stated} 对不上"))
    return problems


def strip_annotations(text: str) -> str:
    return _ANNOT.sub(lambda match: match.group(1), text or "")


def build_numbers(
    evidence_obj: Any, *, prefix: str = "E", start: int = 1, skip_keys: tuple[str, ...] = ("news",),
) -> tuple[dict[str, Decimal], str]:
    """给证据 JSON 里的数值编号。返回编号到值，以及给模型看的编号表。"""
    skipped = set(skip_keys) | set(_SKIP_KEYS)
    numbers: dict[str, Decimal] = {}
    lines: list[str] = []

    def add(path: str, raw: Any) -> None:
        parsed = _parse_number(str(raw).replace(",", ""))
        if parsed is None:
            return
        value, places = parsed
        key = f"{prefix}{start + len(numbers)}"
        numbers[key] = value
        shown = value if places <= 4 else value.quantize(Decimal("0.0001"))
        lines.append(f"{key} = {format(shown, 'f')}  ({path})")

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, item in node.items():
                if key in skipped:
                    continue
                walk(item, f"{path}.{key}" if path else str(key))
            return
        if isinstance(node, (list, tuple)):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")
            return
        if isinstance(node, bool) or node is None:
            return
        if isinstance(node, (int, float, Decimal)):
            add(path, node)
            return
        if isinstance(node, str):
            if _NUMERIC_STR.match(node.strip()):
                add(path, node.strip())
            else:
                for raw in _NUMBER.findall(node):
                    add(path, raw)

    walk(evidence_obj, "")
    return numbers, "\n".join(lines)


def chapter_numbers(
    annotated_text: str, *, prefix: str = "C", start: int = 1,
) -> tuple[dict[str, Decimal], str]:
    """已写章节里的数，给摘要和问题与风险引用。"""
    picked: list[tuple[str, Decimal]] = []
    seen: set[Decimal] = set()

    def add(raw: str) -> None:
        parsed = _parse_number(raw.replace("%", "").replace(",", ""))
        if parsed is None or parsed[0] in seen:
            return
        seen.add(parsed[0])
        picked.append((raw, parsed[0]))

    for stated, _expr in _ANNOT.findall(annotated_text or ""):
        add(stated)
    for raw in _NUMBER.findall(_ANNOT.sub(" ", annotated_text or "")):
        add(raw)
    numbers = {f"{prefix}{start + index}": value for index, (_, value) in enumerate(picked)}
    table = "\n".join(f"{key} = {raw}" for key, (raw, _) in zip(numbers, picked, strict=True))
    return numbers, table


def _in_link_target(text: str, start: int) -> bool:
    """链接文字和地址里的数字不是金额。8.26 亿人次、202511、7047090 都来自引用。"""
    window = text[max(0, start - 240) : start]
    if window.rfind("[") > window.rfind("]"):
        return True
    opened = window.rfind("](")
    if opened >= 0 and ")" not in window[opened + 2 :]:
        return True
    for prefix in ("https://", "http://"):
        found = window.rfind(prefix)
        if found >= 0 and not any(char.isspace() for char in window[found:]):
            return True
    return False


def _matches(value: Decimal, target: Decimal, quantum: Decimal) -> bool:
    try:
        return value.quantize(quantum, rounding=ROUND_HALF_UP) == target
    except InvalidOperation:
        return False


def _same_number(written: str, evidence_values: list[Decimal]) -> bool:
    """按正文的小数位四舍五入后再比。8,161.80 对得上 8161.800000000001。"""
    parsed = _parse_number(written)
    if parsed is None:
        return True
    body, places = parsed
    quantum = Decimal("1") if places == 0 else Decimal("0.1") ** places
    target = body.quantize(quantum, rounding=ROUND_HALF_UP)
    return any(item.quantize(quantum, rounding=ROUND_HALF_UP) == target for item in evidence_values)


# 编号表一行：E90 = 1200000  (path)。不收 C 编号，那是正文里已经写过的数。
_E_LINE = re.compile(
    r"(?<![A-Za-z])(E\d+)\s*=\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?:\s+\(([^)\n]*)\))?"
)
_Entry = tuple[str, Decimal, str]


def _kind(path: str) -> str:
    """路径里的词决定这一列能跟谁运算。没有路径就当未分类。"""
    text = (path or "").lower()
    if any(token in text for token in ("share", "ratio", "pct", "percent", "占比")):
        return "ratio"
    if any(token in text for token in ("qty", "quantity", "case", "count", "boxes", "箱")):
        return "count"
    if any(token in text for token in ("amount", "total", "revenue", "price", "sales", "金额", "target", "gap")):
        return "money"
    return "other"


def _e_blocks(text: str) -> list[list[re.Match[str]]]:
    """连续的 E 行算一张表。JSON 里的换行是反斜杠 n，也当成同一张表。"""
    matches = list(_E_LINE.finditer(text or ""))
    blocks: list[list[re.Match[str]]] = []
    current: list[re.Match[str]] = []
    last_end = -1
    for match in matches:
        gap = text[last_end:match.start()] if last_end >= 0 else ""
        if current and not re.fullmatch(r"(?:\\n|\s)*", gap):
            blocks.append(current)
            current = []
        current.append(match)
        last_end = match.end()
    if current:
        blocks.append(current)
    return blocks


def longest_number_table(text: str) -> str:
    """一段文字里最长的那张 E 编号表。短表是中途草稿，不跟终稿混用。"""
    best: list[re.Match[str]] = []
    for block in _e_blocks(text or ""):
        if len(block) > len(best):
            best = block
    return "\n".join(match.group(0).strip() for match in best)


def _entries_from_table(table: str) -> list[_Entry]:
    entries: list[_Entry] = []
    seen: set[str] = set()
    for match in _E_LINE.finditer(table or ""):
        parsed = _parse_number(match.group(2))
        if parsed is None:
            continue
        key = match.group(1)
        if key in seen:
            continue
        seen.add(key)
        entries.append((key, parsed[0], (match.group(3) or "").strip()))
    return entries


def evidence_entries(evidence: str) -> list[_Entry]:
    """有 E 编号表就只用那张表。没有时才从整段证据里抽数值。"""
    table = longest_number_table(evidence or "")
    if not table and (evidence or "").lstrip().startswith("{"):
        try:
            obj = json.loads(evidence)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("evidence_lines"), str):
            table = longest_number_table(obj["evidence_lines"])
    if table:
        return _entries_from_table(table)
    return [("", value, "") for value in _evidence_values(evidence)]


def _gate_entries(evidence: str, numbers: dict[str, Decimal] | None) -> list[_Entry]:
    parsed = evidence_entries(evidence)
    if any(key for key, _, _ in parsed):
        return parsed
    if numbers is not None:
        return [("", value, "") for value in numbers.values()]
    return parsed


def _display(raw: str) -> tuple[Decimal, Decimal] | None:
    parsed = _parse_number(raw)
    if parsed is None:
        return None
    body, places = parsed
    quantum = Decimal(1) if places == 0 else Decimal("0.1") ** places
    return body.quantize(quantum, rounding=ROUND_HALF_UP), quantum


def _combo_eligible(raw: str, *, percent: bool = False) -> bool:
    """有效数字够多才做组合。百分数本身就是占比，短整数和 8.43 这种天数不参与。"""
    if percent:
        return True
    parsed = _parse_number(raw)
    if parsed is None:
        return False
    value, places = parsed
    if places >= 4:
        return True
    digits = format(abs(value).normalize(), "f").replace(".", "").lstrip("0")
    return len(digits) >= 4


_CITE_GROUP = re.compile(r"^[（(]([^）)]{0,80})[）)]")
_CITE_ID = re.compile(r"E\d+")


def _cited_ids(after: str) -> list[str]:
    """数字紧跟着的括号里的 E 编号。8,161.80（E101、E103）两个都算。"""
    rest = (after or "").lstrip()
    if rest.startswith("%"):
        rest = rest[1:].lstrip()
    group = _CITE_GROUP.match(rest)
    if group is None:
        return []
    return _CITE_ID.findall(group.group(1))


def _id_matches(raw: str, value: Decimal, *, percent: bool, dropped: bool = False) -> bool:
    if _same_number(raw, [value]) or (dropped and _same_number(raw, [-value])):
        return True
    return bool(percent and _percent_scale(raw, [value], percent=True))


def _percent_scale(raw: str, values: list[Decimal], *, percent: bool) -> bool:
    """占比以 0.5174 存在表里、正文写成 51.74%，按百分号换算，不算一步算术。"""
    if not percent:
        return False
    shown = _display(raw)
    if shown is None:
        return False
    target, quantum = shown
    hundred = Decimal(100)
    return any(_matches(value * hundred, target, quantum) for value in values)


def _result_kind(op: str, left: str, right: str) -> str | None:
    if left == "other" or right == "other":
        return "other"
    if op in "+-":
        return left if left == right and left in ("money", "count", "ratio") else None
    if op == "/":
        if left == "money" and right == "count":
            return "money"
        if left == right and left in ("money", "count", "ratio"):
            return "ratio"
        return None
    if op == "*" and (
        {left, right} == {"money", "count"} or (left == right == "ratio")
    ):
        return "money" if "money" in (left, right) else "ratio"
    return None


def _apply(op: str, left: Decimal, right: Decimal) -> Decimal | None:
    if op == "+":
        return left + right
    if op == "-":
        return left - right
    if op == "*":
        return left * right
    if right == 0:
        return None
    return left / right


def _hits(result: Decimal | None, target: Decimal, quantum: Decimal, *, percent: bool) -> bool:
    if result is None:
        return False
    if _matches(result, target, quantum):
        return True
    return bool(percent and _matches(result * Decimal(100), target, quantum))


def _arithmetic_search(raw: str, entries: list[_Entry], *, percent: bool) -> bool:
    """对编号表里的数做一步或两步加减乘除。百分号的 ×100 算单位换算，不占步数。"""
    shown = _display(raw)
    if shown is None or len(entries) < 2:
        return False
    target, quantum = shown
    indexed = [(index, value, _kind(path)) for index, (_, value, path) in enumerate(entries)]
    one: list[tuple[Decimal, str, int, int]] = []
    for left_i, left, left_kind in indexed:
        for right_i, right, right_kind in indexed:
            if left_i == right_i:
                continue
            for op in "+-*/":
                kind = _result_kind(op, left_kind, right_kind)
                if kind is None:
                    continue
                result = _apply(op, left, right)
                if _hits(result, target, quantum, percent=percent):
                    return True
                if result is not None:
                    one.append((result, kind, left_i, right_i))
    for result, kind, _left_i, _right_i in one:
        for _index, value, value_kind in indexed:
            # 第二步允许再用其中一个操作数，(a-b)/b 这种增幅才过得去。
            for op in "+-*/":
                out_kind = _result_kind(op, kind, value_kind)
                if out_kind is None:
                    continue
                if _hits(_apply(op, result, value), target, quantum, percent=percent):
                    return True
    return False


def number_supported(
    raw: str, entries: list[_Entry], *, percent: bool, cited: list[str] | None = None,
    dropped: bool = False,
) -> bool:
    """只负责放行：原样、百分号换算，或一两步算术。对不上就留给调用方，这里不判错。

    正文如果写了（E98），这个数就必须是这些编号之一。不能改用表里另一个数把结果凑出来。
    占比允许编号里存的是 0.5174、正文写成 51.74%。
    """
    named = {key: value for key, value, _path in entries if key}
    known = [named[item] for item in (cited or []) if item in named]
    if known:
        return any(_id_matches(raw, value, percent=percent, dropped=dropped) for value in known)
    values = [value for _, value, _ in entries]
    if dropped and any(_same_number(raw, [-value]) for value in values):
        return True
    if _same_number(raw, values) or _percent_scale(raw, values, percent=percent):
        return True
    if not _combo_eligible(raw, percent=percent):
        return False
    return _arithmetic_search(raw, entries, percent=percent)


def _checked_numbers(report: str):
    """正文里要核对的金额类大数。链接、亿人次、年份跳过。"""
    text = _ANNOT.sub(" ", report or "")
    for section, body in _section_bodies(text):
        for match in _NUMBER.finditer(body):
            raw = match.group(1)
            after = body[match.end() :].lstrip()
            if after.startswith("亿") or _YEAR.match(raw.replace(",", "")) or _in_link_target(body, match.start()):
                continue
            before = body[max(0, match.start() - 12) : match.start()]
            dropped = any(word in before for word in ("下降", "降幅", "减少", "下滑"))
            yield section, raw, after.startswith("%"), _cited_ids(after), dropped


def numbers_pending(
    report: str, evidence: str, numbers: dict[str, Decimal] | None = None,
) -> list[tuple[str, str, list[str]]]:
    """代码放行不了的 (章节, 原文数字, 紧跟的 E 编号)。"""
    entries = _gate_entries(evidence, numbers)
    if not entries:
        return []
    pending: list[tuple[str, str, list[str]]] = []
    seen: set[tuple[str, str]] = set()
    for section, raw, percent, cited, dropped in _checked_numbers(report):
        key = (section, raw.replace(",", ""))
        if key in seen or number_supported(raw, entries, percent=percent, cited=cited, dropped=dropped):
            continue
        seen.add(key)
        pending.append((section, raw, cited))
    return pending


_MAX_REFS = 4
_E_REF = re.compile(r"E\d+")
_WRITTEN_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def parse_written(text: str) -> tuple[Decimal, Decimal] | None:
    """从正文写法取出数值和容差。48.26% 仍是 48.26，不除以 100。万、亿按单位放大。"""
    cleaned = (text or "").replace(",", "").replace("，", "").strip()
    match = _WRITTEN_NUMBER.search(cleaned)
    if match is None:
        return None
    raw = match.group()
    places = len(raw.split(".", 1)[1]) if "." in raw else 0
    value = Decimal(raw)
    rest = cleaned[match.end() :]
    if rest.startswith("%"):
        rest = rest[1:]
    scale = Decimal(1)
    if rest.startswith("万"):
        scale = Decimal(10000)
    elif rest.startswith("亿"):
        scale = Decimal(100000000)
    quantum = Decimal(1) if places == 0 else Decimal(10) ** (-places)
    return value * scale, quantum * scale


def eval_number_expr(expr: str, table: dict[str, Decimal]) -> tuple[Decimal, int]:
    """只允许编号和白名单常数。返回算式结果，以及引用了几次编号。"""
    refs: list[str] = []
    tree = ast.parse((expr or "").translate(_NORMALIZE).strip(), mode="eval")
    if sum(1 for _ in ast.walk(tree)) > _MAX_NODES:
        raise ValueError("表达式过长")

    def walk(node: ast.AST) -> Decimal:
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.Name):
            if _E_REF.fullmatch(node.id) is None or node.id not in table:
                raise ValueError(f"未知编号 {node.id}")
            refs.append(node.id)
            return table[node.id]
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            value = Decimal(str(node.value))
            if value not in _CONSTS:
                raise ValueError(f"不允许的常数 {node.value}")
            return value
        raise ValueError("不允许的写法")

    result = walk(tree)
    if not refs or len(refs) > _MAX_REFS:
        raise ValueError("引用编号个数不合法")
    return result, len(refs)


def verify_number_claim(
    written: str, claim: dict[str, Any] | None, table: dict[str, Decimal], report: str = "",
) -> str:
    """复算 judge 的算式。返回 supported、unsupported 或 contradicted。"""
    if not isinstance(claim, dict):
        return "unsupported"
    verdict = str(claim.get("verdict") or "")
    if verdict == "contradicted":
        quote = str(claim.get("quote") or "")
        return "contradicted" if quote and quote in (report or "") else "unsupported"
    if verdict != "supported":
        return "unsupported"
    parsed = parse_written(str(claim.get("written") or written))
    if parsed is None:
        return "unsupported"
    target, quantum = parsed
    try:
        got, used = eval_number_expr(str(claim.get("expr") or ""), table)
    except (ValueError, SyntaxError, ZeroDivisionError, InvalidOperation):
        return "unsupported"
    # 单个编号按半个显示单位。派生算式的输入自己也四舍五入过，放宽到一个单位。
    limit = quantum * (Decimal("0.5") if used == 1 else Decimal(1))
    if abs(got - target) <= limit + Decimal("1e-9"):
        return "supported"
    return "unsupported"


def score_number_issues(
    report: str,
    evidence: str,
    claims: list[dict[str, Any]] | None = None,
    numbers: dict[str, Decimal] | None = None,
) -> list[dict[str, str]]:
    """原样和算术放行。剩下的有算式就复算，没有就先不放行。"""
    entries = _gate_entries(evidence, numbers)
    table = {key: value for key, value, _path in entries if key}
    if numbers:
        table = {**table, **numbers}
    issues: list[dict[str, str]] = []
    by_written = {
        str(item.get("written")): item
        for item in (claims or [])
        if isinstance(item, dict) and item.get("written")
    }
    for section, raw, _cited in numbers_pending(report, evidence, numbers):
        verdict = verify_number_claim(raw, by_written.get(raw), table, report or "")
        if verdict == "supported":
            continue
        reason = "与正文其他地方矛盾" if verdict == "contradicted" else "不能由编号表算出来"
        issues.append({
            "section": section,
            "issue_type": "hallucination",
            "severity": "critical",
            "description": f"数字 {raw} {reason}",
            "suggestion": "用编号表里的数写；算不出来的数删掉",
        })
    return issues


def meaning_warnings(claims: list[dict[str, Any]] | None) -> list[str]:
    """算式对上了、但 judge 认为含义和正文不符。只告警，不因此判失败。"""
    found: list[str] = []
    for item in claims or []:
        if not isinstance(item, dict):
            continue
        if item.get("verdict") == "supported" and item.get("meaning_ok") is False:
            written = str(item.get("written") or "")
            if written and written not in found:
                found.append(written)
    return found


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
    numbers: dict[str, Decimal] | None = None,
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
    entries = _gate_entries(evidence, numbers)
    named = {key: value for key, value, _path in entries if key}
    if numbers:
        named = {**named, **numbers}
    if entries:
        seen: set[tuple[str, str]] = set()
        for section, body in _section_bodies(text):
            for stated, problem in _annotation_problems(body, named):
                if (section, stated) in seen:
                    continue
                seen.add((section, stated))
                issues.append({
                    "section": section,
                    "issue_type": "hallucination",
                    "severity": "critical",
                    "description": f"数字 {stated}：{problem}",
                    "suggestion": "按编号表重新写表达式；编号表里没有的数就删掉",
                })
            plain = _ANNOT.sub(" ", body)
            for match in _NUMBER.finditer(plain):
                raw = match.group(1)
                key = raw.replace(",", "")
                after = plain[match.end() :].lstrip()
                percent = after.startswith("%")
                # 8.26亿人次是新闻里的人次，不是采购金额。
                if after.startswith("亿"):
                    continue
                before = plain[max(0, match.start() - 12) : match.start()]
                dropped = any(word in before for word in ("下降", "降幅", "减少", "下滑"))
                if (
                    _YEAR.match(key) or (section, key) in seen or _in_link_target(plain, match.start())
                    or number_supported(
                        raw, entries, percent=percent, cited=_cited_ids(after), dropped=dropped,
                    )
                ):
                    continue
                seen.add((section, key))
                issues.append({
                    "section": section,
                    "issue_type": "hallucination",
                    "severity": "critical",
                    "description": f"数字 {raw} 不在编号表里，也没有写成 [[结果 = 表达式]]",
                    "suggestion": "照编号表里的数写；自己算的数写成 [[结果 = 表达式]]；编号表里没有的数删掉",
                })
    return issues


def apply_hard_fixes(report: str) -> str:
    """去掉内部错误码和计算标记。图表位置仍由 turn 处理。"""
    return strip_annotations(strip_budget_errors(report))
