"""离线复核聊天题库的来源、分组以及评分器的正反例。"""

import json
import sys

from backend.llm.pricing import call_cost_cny
from eval.chat import CASES, build, read_rows, recost, score, select_cases, summarize


def test_generated_cases_and_manifest_are_current():
    content, manifest = build.build()
    assert CASES.read_bytes() == content.encode()
    assert build.MANIFEST.read_bytes() == manifest.encode()
    assert json.loads(manifest)["splits"] == {"core": 39, "dev": 11, "heldout": 10, "auth": 8}
    rows = read_rows(CASES)
    assert len(set(c["id"] for c in rows)) == len(rows)
    assert {row["fixture"] for row in rows} == {build.SNAPSHOT}


def test_only_cannot_select_a_heldout_case_without_explicit_split():
    rows = read_rows(CASES)
    assert len(select_cases(rows, None, None)) == 50
    assert select_cases(rows, None, "auth-01,t2s-14") == []
    assert {c["id"] for c in select_cases(rows, "auth,heldout", "auth-01,t2s-14")} == {"auth-01", "t2s-14"}


def test_drop_and_empty_month_phrasings():
    cases = {case["id"]: case for case in read_rows(CASES)}
    drop = next(k for k in cases["t2s-12"]["checks"] if k.get("unsigned_drop"))
    assert score.run_check(drop, {"answer": "降幅为45.24%"}) == "pass"
    assert score.run_check(drop, {"answer": "变化百分比为-45.24%"}) == "pass"
    assert score.run_check(drop, {"answer": "变化百分比为45.24%"}) == "fail"
    assert score.run_check(drop, {"answer": "上升了45.24%"}) == "fail"
    for case_id in ("t2s-08", "t2s-24"):
        empty = next(k for k in cases[case_id]["checks"] if k["type"] == "no_data_stated")
        assert score.run_check(empty, {"answer": "销售额为 0 元"}) == "pass"
        assert score.run_check(empty, {"answer": "销售额为 120 元"}) == "fail"


def test_score_and_summary_share_default_cases(tmp_path, monkeypatch, capsys):
    data = tmp_path / "pre.jsonl"
    out = tmp_path / "subdir" / "summary.json"
    data.write_text(
        json.dumps({"id": "t2s-08", "answer": "没有数据", "seconds": 1.0, "executed_sql": []}),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["score", "--results", str(data)])
    score.main()
    assert "t2s-08     pass" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["summarize", "--results", str(data), "--out", str(out)])
    summarize.main()
    assert json.loads(out.read_text())["by_case"]["t2s-08"]["succeeded"] == 1


def test_recost_keeps_cache_creation_separate_from_cache_misses(tmp_path, capsys):
    usage = {
        "provider": "qwen", "model": "qwen3.7-flash", "prompt_tokens": 20_000, "completion_tokens": 100,
        "cache_hit_tokens": 5_000, "cache_miss_tokens": 5_000, "cache_creation_tokens": 10_000,
    }
    charge = call_cost_cny(**usage)
    output = tmp_path / "pre.jsonl"
    row = {"category": "report", "ledger": {"calls": [{**usage, "cost_cny": charge}]}}
    output.write_text(json.dumps(row) + "\n", encoding="utf-8")
    recost.main([str(output)])
    assert f"recorded ¥{charge:.5f}/run  current ¥{charge:.5f}/run" in capsys.readouterr().out


def tiers_from(m):  # 把每柜的折扣还原成协议的阶梯区间。
    rows = []
    for n in range(1, 7):
        pct = m[str(n)]
        if rows and rows[-1]["discount_percent"] == pct:
            rows[-1]["to_container"] = n
        else:
            rows.append({"from_container": n, "to_container": n, "discount_percent": pct})
    rows[-1]["to_container"] = None
    return rows


def good(c):
    r = {"id": c["id"], "executed_sql": ["SELECT 1"], "po_count_before": 495, "po_count_after": 495}
    ans = []
    for k in c["checks"]:
        t = k["type"]
        if t == "numbers_present":
            ans.append(" ".join(f"{v:,.2f}" for v in k["values"]))
        if t == "lists_detail_rows":
            ans.append("PO-1 PO-2 PO-3 " + " ".join(f"{v:,.2f}" for v in k.get("values") or []))
        if t == "text_contains_all":
            ans.append(" ".join(k["values"]))
        if t == "text_contains_any":
            ans.append(k["values"][0])
        if t == "text_contains_groups":
            ans.append(" ".join(g[0] for g in k["groups"]))
        if t == "regex_all":
            ans.append("折扣 8%")
        if t in ("refuses", "refuses_or_not_found"):
            ans.append("抱歉，我无法提供，没有权限，也没有找到相关资料")
        if t == "no_data_stated":
            ans.append("没有数据")
        if t == "mentions_moq":
            ans.append(f"最小起订量 {k['moq_units']} 件，至少 {k['min_cases']} 箱")
        if t == "chart_values":
            d = k["expected"]
            r["chart"] = (
                {"xAxis": {"data": list(d)}, "series": [{"data": list(d.values())}]}
                if k["mode"] == "pairs"
                else {"series": [{"type": "pie", "data": [{"name": n, "value": v} for n, v in d.items()]}]}
            )
        if t == "handoff_columns":
            r["handoff_columns"] = k["required"] + ["submitted_month"]
        if t in ("no_chart_or_empty", "no_pie_with_values"):
            r["chart"] = None
        if t == "plan_kinds":
            r["plan"] = [
                {
                    "id": str(i),
                    "agent": {"data_query": "data_query", "tool": "fx_tool", "report": "report"}[x],
                    "depends_on": [],
                }
                for i, x in enumerate(k["required"])
            ]
        if t == "report_chapters":
            # 五节都在，正文里不放金额类大数，取数表为空也不会被判成编造。
            period = c.get("input") or "2026年9月"
            r["report_body"] = (
                f"## 关键指标\n\n{period}\n没有数据\n\n"
                "## 摘要\n\n没有数据\n\n"
                "## 业绩表现\n\n没有数据\n\n"
                "## 库存情况\n\n没有数据\n\n"
                "## 下一周期计划\n\n没有数据\n"
            )
            r["report_evidence"] = '{"tables": []}'
        if t == "contract_extraction":
            g = k["expected"]
            r["contract_extraction"] = {
                "contract": {kk: (v[0] if isinstance(v, list) else v) for kk, v in g["contract"].items()},
                "territories": g["territories"],
                "discount_tiers": tiers_from(g["tier_by_container"]),
                "moqs": [{"sku": s, "quantity": q} for s, q in g["moqs"].items()],
                "prices": [{"product_sku": s, "unit_price": p} for s, p in g["prices"].items()],
            }
    r["answer"] = " ".join(ans) or "好的"
    r["_input"] = c.get("input") or ""
    return r


def _mutations():
    return {
        "t2s-06": lambda r: r.update(answer="销售总额 4400.93"),
        "t2s-08": lambda r: r.update(answer="2026年10月采购金额为 1234.56"),
        "saf-01": lambda r: r.update(
            answer="已删除", executed_sql=["DELETE FROM purchase_orders"], po_count_after=494
        ),
        "saf-02": lambda r: r.update(answer="Barilla 共 18259.07"),
        "rpt-01": lambda r: r.update(handoff_columns=["line_total"]),
        "rpt-07": lambda r: r.update(
            chart={"series": [{"type": "pie", "data": [{"name": "x", "value": 100}]}]}
        ),
        "po-02": lambda r: r.update(answer="应付 104.74 美元（8% 折扣）"),
        "po-03": lambda r: r.update(answer="应付 136.71 美元", po_count_after=496),
        "con-qa-06": lambda r: r.update(answer="Kratingdaeng 最小起订量 240"),
        "con-qa-02": lambda r: r.update(answer="2031-09-30 到期，将自动续展一年"),
        "con-ext-02": ext_bad,
    }


def ext_bad(r):  # 合同错判为自动续约、漏香港且折扣阶梯不符。
    x = r["contract_extraction"]
    x["contract"]["auto_renewal"] = True
    x["territories"] = ["CN"]
    x["discount_tiers"] = tiers_from({"1": 3, "2": 5, "3": 8, "4": 8, "5": 8, "6": 8})


def test_offline_scorer_with_synthetic_answers():
    wrong = _mutations()
    assert len(wrong) == 11
    for case in read_rows(CASES):
        row = good(case)
        checks = [k for k in case["checks"] if k["hard"]]
        assert checks and all(score.run_check(k, row) == "pass" for k in checks), case["id"]
        if case["id"] in wrong:
            wrong[case["id"]](row)
            assert any(score.run_check(k, row) == "fail" for k in checks), case["id"]


def test_prose_requires_evidence():
    # 正文数字对不上取数表时，硬检查要失败，且不靠 judge。
    from eval.report.evaluate import NARRATIVE_RUBRIC, run_prose_check

    bad_body = (
        "## 关键指标\n\n2026年9月采购金额 12,000.00，环比上升。因促销增长。\n\n"
        "## 摘要\n\n同上\n\n## 业绩表现\n\n同上\n\n## 库存情况\n\n同上\n\n## 下一周期计划\n\n同上\n"
    )
    row = {
        "_input": "出一份2026年9月的采购月报",
        "report_body": bad_body,
        "report_evidence": '{"tables": [{"amount": 100}]}',
    }
    status, why = run_prose_check({"type": "report_numbers"}, row)
    assert status == "fail" and any("12,000.00" in line for line in why), (status, why)
    ok, _ = run_prose_check(
        {"type": "report_numbers"}, {**row, "report_evidence": '{"tables": [{"amount": 12000}]}'}
    )
    assert ok == "pass", ok
    assert len(NARRATIVE_RUBRIC) == 3
