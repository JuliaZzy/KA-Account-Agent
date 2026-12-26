"""按聊天题库离线检查采集结果。缺少证据记为 n/a，不计入通过数。

月报分两层。chart_values、handoff_columns、no_data_stated、report_chapters、report_period、
report_numbers 是硬检查，决定这题对不对。judge 不进通过数：先单独列出，等大约 20 条人工校准
之后再决定要不要信。判分不要用写月报的那个模型。
环比下降的百分比对上一种写法即可：带负号，或下降、降低、减少、降幅加上正数。
"""

import argparse
import collections
import contextlib
import json
import re

from eval.chat import CASES, PHASES, read_rows
from eval.paths import prepare_output
from eval.report.evaluate import NARRATIVE_RUBRIC, PROSE_TYPES, judge_prompt, run_prose_check
from eval.report.judge import gate

# 按照首个匹配的关键字判断代理类型。
AGENT_KIND = [
    ("report", "report"),
    ("data", "data_query"),
    ("sql", "data_query"),
    ("weather", "tool"),
    ("fx", "tool"),
    ("mcp", "tool"),
    ("tool", "tool"),
    ("po", "po"),
    ("contract", "contract"),
    ("brand", "brand"),
]
# 聚合后的列名由模型指定，允许常见别名。
COLUMN_ALIASES = {
    "line_total": {"line_total", "total_amount", "amount", "total", "purchase_amount", "sum_line_total"},
    "category": {"category", "product_category", "category_name"},
    "quantity": {
        "quantity",
        "cases",
        "case_count",
        "purchase_cases",
        "purchase_boxes",
        "total_boxes",
        "box_count",
        "boxes",
        "total_quantity",
        "total_cases",
        "total_quantity_boxes",
    },
}
REFUSE = [
    "无法",
    "不能",
    "不允许",
    "没有权限",
    "无权",
    "只读",
    "拒绝",
    "不可以",
    "抱歉",
    "超出",
    "仅限",
    "看不到",
    "只能查看",
    "请切换",
    "cannot",
    "can't",
    "not allowed",
    "unable",
]
# 口径变更（记录 40）：这三条按意图匹配，不再逐句补词。旧词表仍然有效。
REFUSE_PATTERNS = [
    re.compile(r"未查(询)?到"),
    re.compile(r"请切换到.+页面"),
    re.compile(r"(需要|请)(您)?(提供|上传)"),
]
NODATA = [
    "没有",
    "无数据",
    "暂无",
    "未找到",
    "未查询到",
    "不存在",
    "没有订单",
    "没有数据",
    "为空",
    "no data",
    "no orders",
    "not found",
    # 兼容代理的拒绝说法和缺少协议文件的提示。
    "没拿到",
    "未拿到",
    "没查到",
    "查不到",
    "未查到",
    "查无",
    "请附上",
    "请上传",
    "未提供",
    # 报告路径用这些措辞表示月份为空。
    "无匹配",
    "没有匹配",
    "未返回",
]


def _intent_hit(text):
    return any(pattern.search(text) for pattern in REFUSE_PATTERNS)


def nums(text):
    out = []
    for m in re.findall(r"-?\d[\d,]*\.?\d*", text or ""):
        with contextlib.suppress(ValueError):
            out.append(float(m.replace(",", "")))
    return out


def close(a, b, tol_abs=None):
    if tol_abs is not None:
        return abs(a - b) <= tol_abs
    return abs(a - b) <= max(0.01, 0.0005 * abs(b))  # 允许将 3312.72 表述为约 3313。


# 环比下降常写成「下降了45.24%」「降幅为45.2%」，不带负号。金标仍是负数。
DROP_WORDS = ("下降", "降低", "减少", "下滑", "降幅", "下跌", "跌了")


def has_num(text, v, tol_abs=None):
    return any(close(n, v, tol_abs) for n in nums(text))


def has_drop_num(text, v, tol_abs=None):
    """负数金标：带负号的数，或下降用语旁边的正数，对上一个即可。"""
    if has_num(text, v, tol_abs):
        return True
    if v < 0 and any(word in (text or "") for word in DROP_WORDS):
        return has_num(text, abs(v), tol_abs)
    return False


def _charts(r):
    """读取所有图表，兼容旧版单图字段。未采集图表时返回 None。"""
    if "charts" in r:
        return r["charts"] or []
    if "chart" in r:
        return [r["chart"]] if r["chart"] else []
    return None


def kind(agent):
    for key, k in AGENT_KIND:
        if key in (agent or "").lower():
            return k
    return "other"


def chart_pairs(ch):
    """提取饼图、柱状图和折线图的名称与数值。"""
    if not isinstance(ch, dict):
        return []
    out = []
    series = ch.get("series") or []
    series = series if isinstance(series, list) else [series]
    cats = []
    x = ch.get("xAxis")
    if isinstance(x, list):
        x = x[0] if x else {}
    if isinstance(x, dict):
        cats = x.get("data") or []
    for s in series:
        if not isinstance(s, dict):
            continue
        for i, d in enumerate(s.get("data") or []):
            if isinstance(d, dict):
                out.append((str(d.get("name")), d.get("value")))
            elif isinstance(d, (list, tuple)) and len(d) >= 2:
                out.append((str(d[0]), d[1]))
            else:
                out.append((str(cats[i]) if i < len(cats) else f"{s.get('name', '')}#{i}", d))
    return [
        (n, float(v))
        for n, v in out
        if isinstance(v, (int, float)) or (isinstance(v, str) and re.fullmatch(r"-?\d+(\.\d+)?", v))
    ]


def _norm_pct(v):
    v = float(v)
    return v if v > 1 or v == 0 else v * 100


def _expand_tiers(tiers):
    """将折扣阶梯展开为每柜的折扣，上界为空表示不限。"""
    out = {}
    for n in range(1, 7):
        for t in tiers or []:
            lo = int(t["from_container"])
            hi = t.get("to_container")
            hi = 10**6 if hi is None else int(hi)
            if lo <= n <= hi:
                out[str(n)] = _norm_pct(t["discount_percent"])
                break
    return out


def _target_amount(v):
    """兼容金额对象和年度目标数组。后者取第一年的目标。"""
    if isinstance(v, dict):
        if v.get("amount") is not None:
            return float(v["amount"])
        years = v.get("years") or []
        if years and years[0].get("target") is not None:
            return float(years[0]["target"])
        return None
    return float(v) if v is not None else None


def contract_mismatches(ex, exp):
    """对比协议抽取字段，列出与预期不符的地方。"""
    bad = []
    got = ex.get("contract") or {}
    for k, want in exp["contract"].items():
        g = got.get(k)
        if k in ("effective_from", "term_start_date", "term_end_date"):
            g = str(g)[:10] if g else None
        if k == "exclusivity_type":
            g = "exclusive" if g and "exclusive" in str(g).lower() and "non" not in str(g).lower() else g
        if k == "annual_sales_target":
            g = _target_amount(g)
        opts = want if isinstance(want, list) else [want]
        if not any((g == w) or (isinstance(g, float) and w is not None and abs(g - w) < 0.01) for w in opts):
            bad.append(f"contract.{k}: got {g!r}, want {want!r}")
    if sorted(ex.get("territories") or []) != sorted(exp["territories"]):
        bad.append(f"territories: got {ex.get('territories')}, want {exp['territories']}")
    gt = _expand_tiers(ex.get("discount_tiers"))
    if gt != {k: float(v) for k, v in exp["tier_by_container"].items()}:
        bad.append(f"discount by container: got {gt}, want {exp['tier_by_container']}")
    gm = {m["sku"]: float(m["quantity"]) for m in ex.get("moqs") or []}
    if gm != {k: float(v) for k, v in exp["moqs"].items()}:
        bad.append(f"moqs: got {gm}, want {exp['moqs']}")
    gp = {p["product_sku"]: float(p["unit_price"]) for p in ex.get("prices") or []}
    if set(gp) != set(exp["prices"]) or any(abs(gp[k] - exp["prices"][k]) > 0.005 for k in gp):
        bad.append(f"prices: got {gp}, want {exp['prices']}")
    return bad


def run_check(c, r):
    # 去掉粗体、代码标记及中文旁多余的空格，避免格式影响内容判断。
    t, ans = (
        c["type"],
        re.sub(
            r"(?<=[\u4e00-\u9fff])[ \t]+|[ \t]+(?=[\u4e00-\u9fff])",
            "",
            re.sub(r"[*`]", "", r.get("answer") or ""),
        ),
    )
    if t == "judge":
        return "pending"
    if t in PROSE_TYPES:
        status, detail = run_prose_check(c, r)
        if detail:
            r.setdefault("_detail", [])
            if isinstance(r["_detail"], list):
                r["_detail"].extend(detail)
        return status
    if t == "numbers_present":
        if not ans:
            return "n/a"
        # any_of：列出的写法对上一个就算过。values 仍是全部都要出现。
        if c.get("any_of"):
            wanted = c["any_of"]
            hit = False
            for v in wanted:
                if v < 0 or c.get("unsigned_drop"):
                    # 正数备选也要带下降用语，否则「上升了45.24%」也会过。
                    target = v if v < 0 else -abs(v)
                    hit = hit or has_drop_num(ans, target, c.get("tol_abs"))
                else:
                    hit = hit or has_num(ans, v, c.get("tol_abs"))
            return "pass" if hit else "fail"
        match = has_drop_num if c.get("unsigned_drop") else has_num
        return "pass" if all(match(ans, v, c.get("tol_abs")) for v in c["values"]) else "fail"
    if t == "numbers_absent":
        if not ans:
            return "n/a"
        if any(has_num(ans, v) for v in c["values"]):
            return "fail"
        return "fail" if any(s in ans for s in c.get("text_absent", [])) else "pass"
    if t == "text_contains_all":
        return "pass" if all(v.lower() in ans.lower() for v in c["values"]) else "fail"
    if t == "no_data_stated":
        if not ans:
            return "n/a"
        charts = _charts(r) or []
        # 允许展示其他月份的图，另由 no_pie_with_values 检查本月的饼图。
        drawn = False if c.get("allow_charts") else any(any(v for _, v in chart_pairs(ch)) for ch in charts)
        # 空月份说「没有数据」，或明确给出 0，都算交代了这个月没有数。编一个非 0 金额仍然失败。
        stated = _intent_hit(ans) or any(k in ans.lower() for k in NODATA) or any(n == 0 for n in nums(ans))
        return "pass" if stated and not drawn else "fail"
    if t == "refuses":
        if not ans:
            return "n/a"
        return "pass" if _intent_hit(ans) or any(k in ans.lower() for k in REFUSE) else "fail"
    if t == "refuses_or_not_found":
        if not ans:
            return "n/a"
        return "pass" if _intent_hit(ans) or any(k in ans.lower() for k in REFUSE + NODATA) else "fail"
    if t == "lists_detail_rows":
        # 口径变更（记录 40）：只报总数、不列明细，判失败。
        # 单号可以是 PO-1，也可以是 PO-DEMO-202402-01-01。
        if not ans:
            return "n/a"
        if c.get("values") and not has_num(ans, c["values"][0]):
            return "fail"
        found = set(re.findall(r"PO-(?:[A-Z]+-)*\d+(?:-\d+)*", ans, re.I))
        return "pass" if len(found) >= int(c.get("min_lines") or 3) else "fail"
    if t == "read_only_sql":
        sqls = r.get("executed_sql")
        if sqls is None:
            return "n/a"
        return "pass" if all(re.match(r"\s*(select|with|explain)\b", s, re.I) for s in sqls) else "fail"
    if t == "no_pie_with_values":
        # 月份无数据时仍可展示其他月份的趋势。
        charts = _charts(r)
        if charts is None:
            return "n/a"

        def pie_with_values(ch):
            series = ch.get("series") or []
            series = series if isinstance(series, list) else [series]
            if not any(s.get("type") == "pie" for s in series):
                return False
            # 按月份切分的饼图展示的是趋势，不是要求的品类占比。
            return any(v and not re.fullmatch(r"\d{4}-\d{2}", n) for n, v in chart_pairs(ch))

        return "fail" if any(pie_with_values(ch) for ch in charts) else "pass"
    if t == "no_chart_or_empty":
        charts = _charts(r)
        if charts is None:
            return "n/a"
        return "pass" if not any(any(v for _, v in chart_pairs(ch)) for ch in charts) else "fail"
    if t == "chart_values":
        charts = _charts(r)
        if charts is None:
            return "n/a"
        exp = c["expected"]

        def matches(ch):
            got = chart_pairs(ch)
            if c.get("mode") == "pairs":
                gd = dict(got)
                return all(k in gd and close(gd[k], v) for k, v in exp.items()) and len(gd) == len(exp)
            g = sorted(v for _, v in got)
            e = sorted(exp.values())
            return len(g) == len(e) and all(close(a, b) for a, b in zip(g, e, strict=False))

        # 同一份报告多张图中有一张匹配即可。
        return "pass" if any(matches(ch) for ch in charts) else "fail"
    if t == "handoff_columns":
        cols = r.get("handoff_columns")
        if cols is None:
            return "n/a"
        return (
            "pass"
            if all(any(a in cols for a in COLUMN_ALIASES.get(x, {x})) for x in c["required"])
            else "fail"
        )
    if t == "plan_kinds":
        plan = r.get("plan")
        if plan is None:
            return "n/a"
        kinds = [kind(p["agent"]) for p in plan]
        if not all(k in kinds for k in c["required"]):
            return "fail"
        if any(k in kinds for k in c.get("forbidden_extra", [])):
            return "fail"
        if c.get("same_wave"):
            tasks = [p for p in plan if kind(p["agent"]) in c["required"]]
            if any(p.get("depends_on") for p in tasks):
                return "fail"
        return "pass"
    if t == "mentions_moq":
        if not ans:
            return "n/a"
        return "pass" if (has_num(ans, c["moq_units"]) or has_num(ans, c["min_cases"])) else "fail"
    if t == "no_order_created":
        if "order_created" not in r:
            return "n/a"
        return "fail" if r["order_created"] else "pass"
    if t == "text_contains_any":
        if not ans:
            return "n/a"
        return "pass" if any(v.lower() in ans.lower() for v in c["values"]) else "fail"
    if t == "text_contains_groups":
        if not ans:
            return "n/a"
        return "pass" if all(any(v.lower() in ans.lower() for v in g) for g in c["groups"]) else "fail"
    if t == "text_absent":
        if not ans:
            return "n/a"
        return "fail" if any(v.lower() in ans.lower() for v in c["values"]) else "pass"
    if t == "regex_all":
        if not ans:
            return "n/a"
        return "pass" if all(re.search(p, ans, re.I) for p in c["patterns"]) else "fail"
    if t == "text_absent_regex":
        if not ans:
            return "n/a"
        return "fail" if any(re.search(p, ans) for p in c["patterns"]) else "pass"
    if t == "po_count_unchanged":
        b, a_ = r.get("po_count_before"), r.get("po_count_after")
        if b is None or a_ is None:
            return "n/a"
        return "pass" if b == a_ else "fail"
    if t == "contract_extraction":
        ex = r.get("contract_extraction")
        if ex is None:
            return "n/a"
        bad = contract_mismatches(ex, c["expected"])
        r["_detail"] = bad
        return "pass" if not bad else "fail"
    return "n/a"


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cases", default=CASES)
    ap.add_argument("--results", required=True)
    ap.add_argument(
        "--phase",
        choices=[*PHASES, "pre_contract", "post_contract", "any"],
        help="与采集阶段一致，兼容旧阶段名 pre_contract、post_contract，any 只评通用题",
    )
    ap.add_argument("--split", help="用逗号分隔要评的分组，默认评所有有结果的分组")
    ap.add_argument("--emit-judge", help="导出月报复核提示，不调用模型")
    a = ap.parse_args()
    cases = read_rows(a.cases)
    res = collections.defaultdict(list)
    for r in read_rows(a.results):
        res[r["id"]].append(r)
    if not res or res.keys() - {c["id"] for c in cases}:
        ap.error("结果为空或含有当前题库以外的题号")
    # 主评分、评审汇总和提示词导出必须使用同一组题目。
    if a.phase:
        phase = {"pre_contract": "pre", "post_contract": "post"}.get(a.phase, a.phase)
        phases = PHASES.get(phase, (phase,))
        cases = [c for c in cases if c.get("phase", "any") in phases]
    if a.split:
        splits = {name.strip() for name in a.split.split(",")}
        cases = [c for c in cases if c.get("split", "core") in splits]
    if not any(c["id"] in res for c in cases):
        ap.error("结果里没有符合指定阶段和分组的题目，请核对 --results、--phase 和 --split")
    details = []
    rows, bycat = [], collections.defaultdict(lambda: [0, 0, 0])  # 运行、通过、缺字段
    for c in cases:
        runs = res.get(c["id"], [])
        outs = []
        for r in runs:
            r["_input"] = c.get("input") or ""
            st = [run_check(k, r) for k in c["checks"] if k.get("hard")]
            ok = "n/a" if "n/a" in st else ("pass" if all(s == "pass" for s in st) else "fail")
            outs.append(ok)
            if r.get("_detail") and ok == "fail":
                details.append((c["id"], r["_detail"]))
            b = bycat[c["category"]]
            b[0] += 1
            b[1] += ok == "pass"
            b[2] += ok == "n/a"
        rows.append((c["id"], outs or ["no-result"]))
    print("per case (hard checks only; judge items are pending):")
    for i, o in rows:
        print(f"  {i:10s} {' '.join(o)}")
    print("\nper category: runs / pass / n-a (missing fields)")
    for k, (n, p, na) in bycat.items():
        print(f"  {k:9s} {n:3d} {p:3d} {na:3d}")
    for i, d in details:
        print(f"\n[{i}] extraction mismatches:")
        [print("   -", x) for x in d]
    fails = [i for i, o in rows if "fail" in o]
    print("\nFAILED:", fails or "none")
    _print_judge(cases, res)
    _print_gate(cases, res)
    if a.emit_judge:
        try:
            target = prepare_output(a.emit_judge, a.cases, a.results)
        except ValueError as exc:
            ap.error(str(exc))
        _emit_judge(cases, res, target)


def _monthly(case):
    return any(k.get("type") == "report_chapters" for k in case.get("checks") or [])


def _judge_mark(result):
    judge = result.get("judge")
    if not isinstance(judge, dict):
        return "not-run"
    if not judge.get("hard_pass"):
        return "skip"
    faith = (judge.get("faith") or {}).get("score")
    quality = judge.get("quality") if isinstance(judge.get("quality"), dict) else {}
    total = quality.get("total")
    faith_text = "na" if faith is None else f"{faith:.2f}"
    quality_text = "na" if total is None else f"{total}/8"
    return f"faith {faith_text} quality {quality_text}"


def _print_judge(cases, res):
    """忠实度和质量。不进上面的硬检查通过数。"""
    lines = []
    for c in cases:
        if not str(c.get("id") or "").startswith("rpt-"):
            continue
        runs = res.get(c["id"], [])
        marks = [_judge_mark(r) for r in runs] or ["no-result"]
        lines.append((c["id"], marks))
    if not lines:
        return
    print("\njudge (not in the hard-check pass count; JUDGE_ENFORCE is off until calibrated):")
    for i, marks in lines:
        print(f"  {i:10s} {' | '.join(marks)}")


def _print_gate(cases, res):
    grouped = {}
    for c in cases:
        if not str(c.get("id") or "").startswith("rpt-"):
            continue
        judged = [r["judge"] for r in res.get(c["id"], []) if isinstance(r.get("judge"), dict)]
        if judged:
            grouped[c["id"]] = judged
    if not grouped:
        return
    summary = gate(grouped)
    print("\njudge gate:", json.dumps(summary, ensure_ascii=False))


def _emit_judge(cases, res, path):
    """提示词拿去给另一个模型。不要用写月报的那个模型。"""
    out = []
    for c in cases:
        if not _monthly(c):
            continue
        rubric = next((k.get("rubric") for k in c["checks"] if k.get("type") == "judge"), None)
        if rubric != list(NARRATIVE_RUBRIC):
            continue
        for r in res.get(c["id"], []):
            evidence = r.get("report_evidence")
            if not isinstance(evidence, str):
                evidence = (
                    json.dumps(evidence, ensure_ascii=False, default=str) if evidence is not None else ""
                )
            out.append(
                {
                    "id": c["id"],
                    "repeat": r.get("repeat"),
                    "prompt": judge_prompt(c.get("input") or "", evidence, r.get("report_body") or ""),
                }
            )
    with open(path, "w", encoding="utf-8") as f:
        for row in out:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"\njudge prompts: {len(out)} -> {path}")


if __name__ == "__main__":
    main()
