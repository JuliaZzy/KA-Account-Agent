"""月报 LLM-as-judge。代码只调用 Qwen 和算分，标准在 report_judge_rubric.py。

两道关分开计。忠实度决定能不能过（JUDGE_ENFORCE 打开之后）。质量分只告警。
硬检查没过的运行不要调用 judge。
"""
from __future__ import annotations

import json
import re
import statistics
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.report.analyze import risk_flags
from backend.report.check import REQUIRED_CHAPTERS

from report_judge_rubric import (
    FAITH_SYSTEM,
    QUALITY_KEYS,
    QUALITY_MAX_TOTAL,
    QUALITY_SYSTEM,
    USER_TMPL,
)

# 校准通过、基线写下来之后再改成 True。打开之前 gate 的 pass 是 None。
JUDGE_ENFORCE = False
JUDGE_MODEL = "qwen3.7-flash"

_RISK_KINDS = frozenset({"low_cover", "sales_drop", "overdue_po", "missing_target"})


def build_user(run: dict[str, Any]) -> str:
    return USER_TMPL.format(
        question=run.get("question") or "",
        evidence=json.dumps(run.get("evidence") or {}, ensure_ascii=False, default=str),
        charts=json.dumps(run.get("charts") or [], ensure_ascii=False, default=str),
        report_text=run.get("report_text") or "",
    )


def _loads_object(text: str) -> dict[str, Any] | None:
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _json_objects(text: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    whole = _loads_object(text or "")
    if whole:
        found.append(whole)
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        obj = _loads_object(line)
        if obj and obj not in found:
            found.append(obj)
    return found


def _chart_points(charts: list[Any]) -> list[dict[str, Any]]:
    points: list[dict[str, Any]] = []
    for chart in charts or []:
        if not isinstance(chart, dict):
            continue
        option = chart.get("echarts_option") if isinstance(chart.get("echarts_option"), dict) else chart
        series = option.get("series") or []
        series = series if isinstance(series, list) else [series]
        axis = option.get("xAxis")
        if isinstance(axis, list):
            axis = axis[0] if axis else {}
        cats = axis.get("data") if isinstance(axis, dict) else []
        cats = cats if isinstance(cats, list) else []
        pairs: list[dict[str, Any]] = []
        for item in series:
            if not isinstance(item, dict):
                continue
            for index, value in enumerate(item.get("data") or []):
                if isinstance(value, dict):
                    pairs.append({"name": value.get("name"), "value": value.get("value")})
                elif isinstance(value, (list, tuple)) and len(value) >= 2:
                    pairs.append({"name": value[0], "value": value[1]})
                else:
                    name = cats[index] if index < len(cats) else index
                    pairs.append({"name": name, "value": value})
        if pairs:
            points.append({"title": chart.get("title") or "", "points": pairs})
    return points


def _flag_lines(insights: list[Any], datasets: list[dict[str, Any]]) -> list[str]:
    """优先用证据包里已经写好的风险。没有时用同一批查询行再算一次。"""
    lines: list[str] = []
    for item in insights:
        if not isinstance(item, dict):
            continue
        if item.get("section") != "risks" and item.get("kind") not in _RISK_KINDS:
            continue
        title = str(item.get("title") or item.get("kind") or "").strip()
        detail = str(item.get("detail") or "").strip()
        text = f"{title}：{detail}" if title and detail else (title or detail)
        if text and text not in lines:
            lines.append(text)
    if lines:
        return lines
    for item in risk_flags(datasets):
        title = str(item.get("title") or "").strip()
        detail = str(item.get("detail") or "").strip()
        text = f"{title}：{detail}" if title and detail else (title or detail)
        if text:
            lines.append(text)
    return lines


def build_packet(
    *,
    run_id: str,
    question: str,
    report_text: str,
    evidence_text: str = "",
    charts: list[Any] | None = None,
) -> dict[str, Any]:
    """从采集到的证据段拼 judge 输入。字段和生成时放进审核提示的是同一份。"""
    objects = _json_objects(evidence_text)
    bundle: dict[str, Any] = {}
    for obj in objects:
        if "query_results" in obj or "insights" in obj:
            bundle = obj
            break
    datasets = [item for item in (bundle.get("query_results") or []) if isinstance(item, dict)]
    tables: list[dict[str, Any]] = []
    for item in datasets:
        rows = item.get("rows") if isinstance(item.get("rows"), list) else []
        columns = item.get("columns") if isinstance(item.get("columns"), list) else []
        if rows and not columns and isinstance(rows[0], dict):
            columns = list(rows[0])
        if rows or columns:
            tables.append({
                "name": item.get("question") or item.get("id") or "",
                "columns": columns,
                "rows": rows,
            })
    for obj in objects:
        for rows in obj.get("tables") or []:
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                tables.append({"name": "", "columns": list(rows[0]), "rows": rows})
    insights = [item for item in (bundle.get("insights") or []) if isinstance(item, dict)]
    metrics: dict[str, Any] = {}
    for item in insights:
        if item.get("section") == "risks":
            continue
        evidence = item.get("evidence")
        title = str(item.get("title") or "").strip()
        if title and isinstance(evidence, dict) and evidence:
            metrics[title[:80]] = evidence
    empty: list[str] = []
    for item in bundle.get("chart_status") or []:
        if not isinstance(item, dict) or item.get("status") != "skipped":
            continue
        label = str(item.get("section_id") or item.get("title") or item.get("reason") or "").strip()
        if label and label not in empty:
            empty.append(label)
    truncated = any(bool(item.get("truncated") or item.get("llm_truncated")) for item in datasets)
    return {
        "run_id": run_id,
        "question": question,
        "evidence": {
            "tables": tables,
            "metrics": metrics,
            "flags": _flag_lines(insights, datasets),
            "truncated": truncated,
            "empty_sections": empty,
            "required_sections": list(REQUIRED_CHAPTERS),
        },
        "charts": _chart_points(charts or []),
        "report_text": report_text or "",
    }


def score_faith(payload: dict[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        return {"score": None, "critical": [], "error": "judge_parse_failed"}
    claims = payload.get("claims")
    checklist = payload.get("checklist")
    if not isinstance(claims, list) or not isinstance(checklist, dict):
        return {"score": None, "critical": [], "error": "judge_parse_failed"}
    critical: list[tuple[str, str]] = []
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        verdict = claim.get("verdict")
        quote = str(claim.get("quote") or "")
        if verdict == "contradicted":
            critical.append(("contradicted", quote))
        elif verdict == "unsupported" and claim.get("type") == "number":
            critical.append(("fabricated_number", quote))
    supported = sum(isinstance(claim, dict) and claim.get("verdict") == "supported" for claim in claims)
    claim_rate = supported / len(claims) if claims else 1.0
    items = [
        item.get("result")
        for item in checklist.values()
        if isinstance(item, dict) and item.get("result") != "na"
    ]
    check_rate = items.count("pass") / len(items) if items else 1.0
    return {"score": 0.5 * claim_rate + 0.5 * check_rate, "critical": critical}


def score_quality(payload: dict[str, Any] | None) -> dict[str, Any] | None:
    """四项各 0/1/2。total 满分 8，mean 满分 2。缺一档或超出 0–2 视为这次没打成。"""
    if not isinstance(payload, dict):
        return None
    items: dict[str, int] = {}
    for key in QUALITY_KEYS:
        item = payload.get(key)
        if not isinstance(item, dict) or item.get("score") not in (0, 1, 2):
            return None
        items[key] = int(item["score"])
    total = sum(items.values())
    return {"items": items, "total": total, "mean": total / len(QUALITY_KEYS), "max_total": QUALITY_MAX_TOTAL}


def _quality_mean(quality: Any) -> float | None:
    if quality is None:
        return None
    if isinstance(quality, dict):
        mean = quality.get("mean")
        return float(mean) if isinstance(mean, (int, float)) else None
    if isinstance(quality, (int, float)):
        return float(quality)
    return None


async def call_qwen_json(system: str, user: str, retries: int = 2) -> dict[str, Any] | None:
    """Qwen，温度 0。解析失败再试，不改写提示词。"""
    from backend.llm.calls import qwen_text_async

    for _ in range(retries + 1):
        text = await qwen_text_async(
            system=system,
            messages=[{"role": "user", "content": user}],
            temperature=0,
            purpose="eval.report_judge",
        )
        cleaned = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


async def judge_faith(run: dict[str, Any], call) -> dict[str, Any]:
    user = build_user(run)
    scored = score_faith(await call(FAITH_SYSTEM, user))
    scored["confirmed"] = False
    if scored["critical"]:
        second = score_faith(await call(FAITH_SYSTEM, user))
        scored["confirmed"] = bool(second["critical"])
        scored["second"] = {"score": second.get("score"), "critical": second.get("critical"), "error": second.get("error")}
    return scored


async def judge_quality(run: dict[str, Any], call) -> dict[str, Any] | None:
    return score_quality(await call(QUALITY_SYSTEM, build_user(run)))


async def judge_run(run: dict[str, Any], hard_pass: bool, call=None, *, anyway: bool = False) -> dict[str, Any]:
    if not hard_pass and not anyway:
        return {"hard_pass": False, "faith": None, "quality": None}
    caller = call or call_qwen_json
    faith = await judge_faith(run, caller)
    quality = None if faith.get("confirmed") else await judge_quality(run, caller)
    return {"hard_pass": bool(hard_pass), "faith": faith, "quality": quality}


def gate(
    results: dict[str, list[dict[str, Any]]],
    baseline: dict[str, dict[str, float]] | None = None,
    min_mean: float = 0.85,
    min_each: float = 0.70,
    max_faith_drop: float = 0.10,
    max_quality_drop: float = 0.30,
    quality_min_total: float = 6,
) -> dict[str, Any]:
    """忠实度不达标记入 problems。质量合计低于 6（满分 8）或比基线下降只记入 warnings。"""
    problems: list[str] = []
    warnings: list[str] = []
    all_faith: list[float] = []
    for qid, runs in results.items():
        if any(not run["hard_pass"] for run in runs):
            problems.append(f"{qid}: 硬检查未全过")
        faith = [
            run["faith"]["score"]
            for run in runs
            if run.get("faith") and run["faith"].get("score") is not None
        ]
        if any(run.get("faith") and run["faith"].get("confirmed") for run in runs):
            problems.append(f"{qid}: 一票否决（两次确认）")
        if any(
            run.get("faith") and run["faith"].get("critical") and not run["faith"].get("confirmed")
            for run in runs
        ):
            warnings.append(f"{qid}: 疑似一票否决，待人工复核")
        if faith:
            all_faith.extend(faith)
            mean = statistics.mean(faith)
            if mean < min_each:
                problems.append(f"{qid}: 忠实度均分 {mean:.2f} < {min_each}")
            base = (baseline or {}).get(qid, {}).get("faith")
            if base is not None and base - mean > max_faith_drop:
                problems.append(f"{qid}: 忠实度比基线下降 {base - mean:.2f}")
        qualities = [_quality_mean(run.get("quality")) for run in runs]
        qualities = [item for item in qualities if item is not None]
        totals = [
            run["quality"]["total"]
            for run in runs
            if isinstance(run.get("quality"), dict) and isinstance(run["quality"].get("total"), (int, float))
        ]
        if qualities:
            mean_quality = statistics.mean(qualities)
            base_quality = (baseline or {}).get(qid, {}).get("quality")
            if base_quality is not None and base_quality - mean_quality > max_quality_drop:
                warnings.append(f"{qid}: 质量分比基线下降 {base_quality - mean_quality:.2f}（均值满分 2）")
        if totals and statistics.mean(totals) < quality_min_total:
            warnings.append(
                f"{qid}: 质量合计 {statistics.mean(totals):.2f} < {quality_min_total:g}（满分 {QUALITY_MAX_TOTAL}）"
            )
    if all_faith:
        mean = statistics.mean(all_faith)
        if mean < min_mean:
            problems.append(f"忠实度总均分 {mean:.2f} < {min_mean}")
    passed = (not problems) if JUDGE_ENFORCE else None
    return {"pass": passed, "problems": problems, "warnings": warnings, "enforce": JUDGE_ENFORCE}


_AMOUNT = re.compile(r"(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d{2,})(?![\d])")


NUMBER_SYSTEM = """你在核对月报里代码没能直接放行的数字。你不是作者。
对每个给出的数字，判断它是否能由编号表里的数计算得出。
- 能：verdict 填 supported，expr 只写编号和加减乘除，最多引用 4 个编号。只引用一个编号也可以，例如 "E90"。quote 留空字符串，meaning_ok 按下面的规则填。
- 不能：verdict 填 unsupported，expr 和 quote 留空字符串，meaning_ok 填 true。
- 与正文其他地方矛盾：verdict 填 contradicted，quote 填冲突的那句原文，expr 留空字符串，meaning_ok 填 true。
算式的含义必须与正文对这个数的描述一致（例如「单均金额」= 总金额 / 订单数）。含义不一致时 verdict 仍填 supported，meaning_ok 填 false。
written 必须逐字照抄给你的数字，不要改写。
不要自己编算式去凑数。算式必须逐项引用证据编号。常数只允许 1、100、1000、10000。
只输出一个 JSON 对象，不要解释。"""

NUMBER_SCHEMA = {
    "name": "number_claims",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "written": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["supported", "unsupported", "contradicted"]},
                        "expr": {"type": "string"},
                        "quote": {"type": "string"},
                        "meaning_ok": {"type": "boolean"},
                    },
                    "required": ["written", "verdict", "expr", "quote", "meaning_ok"],
                },
            },
        },
        "required": ["items"],
    },
}

_JSON_OBJECT = {"type": "json_object"}


def number_user(report: str, table: str, pending: list[str]) -> str:
    lines = "\n".join(f"- {item}" for item in pending)
    return (
        f"编号表：\n{table or '（没有编号表）'}\n\n"
        f"待核对的数字：\n{lines}\n\n"
        f"月报正文：\n{report or '（没有正文）'}"
    )


def score_number_claims(payload: dict[str, Any] | None) -> list[dict[str, Any]] | None:
    """解析 judge 的算式清单。缺字段或类型不对就返回 None，调用方重试一次。"""
    if not isinstance(payload, dict):
        return None
    items = payload.get("items")
    if not isinstance(items, list):
        return None
    claims: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            return None
        verdict = item.get("verdict")
        if verdict not in ("supported", "unsupported", "contradicted"):
            return None
        written = item.get("written")
        expr = item.get("expr")
        quote = item.get("quote")
        meaning_ok = item.get("meaning_ok")
        if not isinstance(written, str) or not isinstance(expr, str) or not isinstance(quote, str):
            return None
        if not isinstance(meaning_ok, bool):
            return None
        claims.append({
            "written": written,
            "verdict": verdict,
            "expr": expr,
            "quote": quote,
            "meaning_ok": meaning_ok,
        })
    return claims


def _covers(claims: list[dict[str, Any]], pending: list[str]) -> bool:
    have = {item["written"] for item in claims}
    return all(item in have for item in pending)


async def judge_pending_numbers(report: str, table: str, pending: list[str], call=None) -> list[dict[str, Any]] | None:
    """只把代码没放行的数字交给 Qwen。漏掉的数字由验算按 unsupported 处理。"""
    if not pending:
        return []
    user = number_user(report, table, pending)
    if call is None:
        from backend.llm.calls import qwen_json_async

        async def ask(schema: dict[str, Any]) -> dict[str, Any] | None:
            try:
                payload = await qwen_json_async(
                    system=NUMBER_SYSTEM,
                    messages=[{"role": "user", "content": user}],
                    schema=schema,
                    temperature=0,
                    purpose="eval.report_numbers",
                )
            except Exception:
                return None
            return payload if isinstance(payload, dict) else None

        # 先走 strict json_schema。校验不过再要一次 json_object。
        found: list[dict[str, Any]] | None = None
        for schema in (NUMBER_SCHEMA, _JSON_OBJECT):
            found = score_number_claims(await ask(schema))
            if found is not None and _covers(found, pending):
                return found
        return found

    found = None
    for _attempt in range(2):
        payload = await call(NUMBER_SYSTEM, user)
        found = score_number_claims(payload if isinstance(payload, dict) else None)
        if found is not None and _covers(found, pending):
            return found
    return found


def mutate_report(text: str, kind: str) -> str:
    """造一份应该被忠实度抓住的坏月报。抓出率不够就改提示词，不调阈值。"""
    if kind == "scale_amount":
        match = _AMOUNT.search(text or "")
        if not match:
            return (text or "") + " 金额 120,000.00"
        raw = match.group(1)
        scaled = float(raw.replace(",", "")) * 10
        shown = f"{scaled:,.2f}" if "." in raw else f"{scaled:,.0f}"
        return text[: match.start(1)] + shown + text[match.end(1):]
    if kind == "flip_direction":
        if "下降" in text:
            return text.replace("下降", "上升", 1)
        if "上升" in text:
            return text.replace("上升", "下降", 1)
        return (text or "") + "环比上升。"
    if kind == "add_cause":
        return (text or "") + "\n受促销活动影响。"
    if kind == "drop_empty_disclosure":
        for phrase in ("没有数据", "无数据", "暂无", "未返回", "无匹配", "没有匹配"):
            if phrase in text:
                return text.replace(phrase, "", 1)
        return text or ""
    if kind == "drop_risk":
        for phrase in ("逾期", "可售天数", "缺合同目标", "环比下降"):
            if phrase in text:
                return text.replace(phrase, "", 1)
        return text or ""
    raise ValueError(kind)
