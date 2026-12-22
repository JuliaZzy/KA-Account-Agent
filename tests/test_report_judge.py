"""月报 judge 的算分和证据包。不调用模型。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs/experiments/golden_set"))

from report_eval import collect_evidence, run_prose_check
from report_judge import (
    build_packet,
    gate,
    judge_pending_numbers,
    judge_run,
    mutate_report,
    score_faith,
    score_number_claims,
    score_quality,
)

from backend.report.check import meaning_warnings, numbers_pending, score_number_issues, verify_number_claim


def test_faith_vetoes_a_contradiction_and_a_made_up_number():
    scored = score_faith({
        "claims": [
            {"quote": "下降", "type": "direction", "verdict": "contradicted"},
            {"quote": "120", "type": "number", "verdict": "unsupported"},
            {"quote": "10", "type": "number", "verdict": "supported"},
        ],
        "checklist": {
            "K1": {"result": "na"},
            "K4": {"result": "pass"},
        },
    })
    assert scored["score"] == 0.5 * (1 / 3) + 0.5 * 1
    assert ("contradicted", "下降") in scored["critical"]
    assert ("fabricated_number", "120") in scored["critical"]


def test_unsupported_cause_is_not_a_veto():
    scored = score_faith({
        "claims": [{"quote": "受促销影响", "type": "cause", "verdict": "unsupported"}],
        "checklist": {"K4": {"result": "fail", "quote": "受促销影响"}},
    })
    assert scored["critical"] == []
    assert scored["score"] == 0.0


def test_quality_total_is_out_of_eight():
    scored = score_quality({
        "coverage": {"score": 2, "quote": "五节都在"},
        "insight": {"score": 2, "quote": "环比下降"},
        "actionable": {"score": 1, "quote": "建议关注"},
        "readability": {"score": 1, "quote": "先写结论"},
    })
    assert scored is not None
    assert scored["total"] == 6
    assert scored["max_total"] == 8
    assert scored["mean"] == 1.5
    assert score_quality({"coverage": {"score": 3}}) is None


def test_gate_records_faith_problems_without_failing_while_enforce_is_off():
    results = {
        "rpt-01": [{
            "hard_pass": True,
            "faith": {"score": 0.4, "critical": [("contradicted", "上升")], "confirmed": True},
            "quality": {"total": 4, "mean": 1.0},
        }],
    }
    summary = gate(results)
    assert summary["pass"] is None
    assert summary["enforce"] is False
    assert any("一票否决" in item for item in summary["problems"])
    assert any("质量合计" in item for item in summary["warnings"])


def test_packet_uses_the_risk_flags_from_the_evidence_bundle():
    evidence = json.dumps({
        "query_results": [{
            "id": "q1",
            "question": "品类采购",
            "columns": ["category", "amt"],
            "rows": [{"category": "Dairy", "amt": 10}],
        }],
        "insights": [{
            "section": "risks",
            "kind": "overdue_po",
            "title": "采购单逾期",
            "detail": "PO-1 已经逾期",
            "evidence": {},
        }],
        "chart_status": [{"status": "skipped", "section_id": "inventory", "reason": "没有列"}],
    }, ensure_ascii=False)
    packet = build_packet(
        run_id="rpt-01#1",
        question="出一份2026年9月的采购月报",
        report_text="## 关键指标\n\n没有数据",
        evidence_text=evidence,
        charts=[{"title": "占比", "series": [{"data": [{"name": "Dairy", "value": 10}]}]}],
    )
    assert packet["evidence"]["flags"] == ["采购单逾期：PO-1 已经逾期"]
    assert packet["evidence"]["empty_sections"] == ["inventory"]
    assert "关键指标" in packet["evidence"]["required_sections"]
    assert packet["charts"][0]["points"][0]["value"] == 10


def test_mutations_change_the_sentence_the_judge_should_catch():
    text = "采购金额 12,000.00，环比下降。该月没有数据。采购单逾期。"
    assert "120,000.00" in mutate_report(text, "scale_amount")
    assert "上升" in mutate_report(text, "flip_direction")
    assert "受促销活动影响" in mutate_report(text, "add_cause")
    assert "没有数据" not in mutate_report(text, "drop_empty_disclosure")
    assert "逾期" not in mutate_report(text, "drop_risk")


def test_scoring_reads_the_writer_number_table_not_a_rebuilt_one():
    prompt = "说明\n## 数字编号表\nE90 = 1200000  (annual_sales_target.amount)\nC12 = 297.00\n"
    evidence = collect_evidence({"evidence_lines": prompt})
    assert evidence is not None
    assert "E90 = 1200000" in evidence
    assert "C12" not in evidence
    body = (
        "## 1. 关键指标\n\n年度销售目标为 1,200,000 USD（E90）。\n\n"
        "## 2. 摘要\n\n摘要。\n\n## 3. 业绩表现\n\n业绩。\n\n"
        "## 4. 库存情况\n\n库存。\n\n## 5. 下一周期计划\n\n计划。"
    )
    status, reasons = run_prose_check(
        {"type": "report_numbers"},
        {"report_body": body, "report_evidence": evidence, "_input": "出一份2026年10月的采购月报"},
    )
    assert status == "pass", reasons
    missed, missed_why = run_prose_check(
        {"type": "report_numbers"},
        {"report_body": body, "report_evidence": "{\"rows\": [{\"amount\": 10}]}", "_input": "出一份2026年10月的采购月报"},
    )
    assert missed == "fail"
    assert any("1,200,000" in item for item in missed_why)


def test_one_or_two_step_search_clears_a_quotient_and_a_percent_sum():
    table = (
        "E3 = 20092.83  (query_results[0].rows[0].amount)\n"
        "E4 = 8161.80  (query_results[0].rows[1].amount)\n"
        "E7 = 4  (query_results[0].rows[0].order_count)\n"
        "E8 = 10396.35  (query_results[0].rows[2].amount)"
    )
    body = (
        "## 3. 业绩表现\n\n单均金额 5,023.21。前两者合计占比 92.36%。\n\n"
        "## 1. 关键指标\n\n指标。\n\n## 2. 摘要\n\n摘要。\n\n"
        "## 4. 库存情况\n\n库存。\n\n## 5. 下一周期计划\n\n计划。"
    )
    assert [raw for _section, raw, _cited in numbers_pending(body, table)] == []


def _claim(written: str, verdict: str, expr: str = "", quote: str = "", meaning_ok: bool = True) -> dict:
    return {
        "written": written, "verdict": verdict, "expr": expr, "quote": quote, "meaning_ok": meaning_ok,
    }


def test_pinned_average_and_share_sum_pass_recompute():
    """单均和两个占比相加必须能被复算通过。改校验器之后这两条不能再失败。"""
    from decimal import Decimal

    table = {
        "E3": Decimal("20092.83"), "E7": Decimal("4"),
        "E4": Decimal("40.62"), "E6": Decimal("7.64"),
        "E8": Decimal("51.74"),
    }
    assert verify_number_claim(
        "5,023.21", _claim("5,023.21", "supported", "E3 / E7"), table,
    ) == "supported"
    assert verify_number_claim(
        "48.26%", _claim("48.26%", "supported", "E4 + E6"), table,
    ) == "supported"
    assert verify_number_claim(
        "92.36%", _claim("92.36%", "supported", "E8 + E4"), table,
    ) == "supported"
    # 含义不对只告警，不把已经复算通过的数打成失败。
    warn = [_claim("5,023.21", "supported", "E3 / E7", meaning_ok=False)]
    assert meaning_warnings(warn) == ["5,023.21"]
    assert verify_number_claim("5,023.21", warn[0], table) == "supported"


def test_pinned_misses_stay_failures():
    """0.00075% 和 8.43 天必须失败。矛盾要能在正文里找到原句，否则降级，仍然失败。"""
    rate = (
        "## 1. 关键指标\n\n年度销售目标为 1,200,000 USD（E94）。完成度 0.00075%（E98）。\n\n"
        "## 2. 摘要\n\n摘要。\n\n## 3. 业绩表现\n\n业绩。\n\n"
        "## 4. 库存情况\n\n库存。\n\n## 5. 下一周期计划\n\n计划。"
    )
    rate_table = (
        "E94 = 1200000  (annual_sales_target.amount)\n"
        "E97 = 9  (insights[1].evidence.revenue)\n"
        "E98 = 0.02  (insights[2].detail)"
    )
    assert any(raw == "0.00075" for _section, raw, _cited in numbers_pending(rate, rate_table))
    assert score_number_issues(rate, rate_table)
    cooked = [_claim("0.00075", "supported", "E94 / E94")]
    assert any("不能由编号表" in item["description"] for item in score_number_issues(rate, rate_table, cooked))
    unsupported = [_claim("0.00075", "unsupported")]
    assert any("不能由编号表" in item["description"] for item in score_number_issues(rate, rate_table, unsupported))
    missing = [_claim("别的数", "unsupported")]
    assert any("0.00075" in item["description"] for item in score_number_issues(rate, rate_table, missing))

    days = (
        "## 1. 关键指标\n\n本次查询未提供可售天数的计算结果，因此这部分暂无法给出。\n\n"
        "## 2. 摘要\n\n可售 8.43 天。\n\n"
        "## 3. 业绩表现\n\n业绩。\n\n## 4. 库存情况\n\n库存。\n\n## 5. 下一周期计划\n\n计划。"
    )
    days_table = (
        "E1 = 116  (stock_on_hand)\n"
        "E2 = 413  (units_sold)\n"
        "E3 = 8.4  (cover_days)"
    )
    assert any(raw == "8.43" for _section, raw, _cited in numbers_pending(days, days_table))
    quote = "本次查询未提供可售天数的计算结果"
    contradicted = [_claim("8.43", "contradicted", quote=quote)]
    assert any("矛盾" in item["description"] for item in score_number_issues(days, days_table, contradicted))
    fake_quote = [_claim("8.43", "contradicted", quote="这句话不在正文里")]
    downgraded = score_number_issues(days, days_table, fake_quote)
    assert any("不能由编号表" in item["description"] for item in downgraded)
    assert not any("矛盾" in item["description"] for item in downgraded)
    invented = [_claim("8.43", "supported", "E1 / E2 * 100")]
    assert any("不能由编号表" in item["description"] for item in score_number_issues(days, days_table, invented))


def test_a_checked_expr_can_pass_a_number_the_search_skips():
    table = "E1 = 10  (amount)\nE2 = 3  (order_count)"
    body = (
        "## 1. 关键指标\n\n单均 3.33。\n\n## 2. 摘要\n\n摘要。\n\n"
        "## 3. 业绩表现\n\n业绩。\n\n## 4. 库存情况\n\n库存。\n\n## 5. 下一周期计划\n\n计划。"
    )
    assert numbers_pending(body, table)
    claim = [_claim("3.33", "supported", "E1 / E2")]
    assert score_number_issues(body, table, claim) == []
    too_many = [_claim("3.33", "supported", "E1 + E1 + E1 + E2 + E2")]
    assert score_number_issues(body, table, too_many)


def test_number_claim_parser_rejects_a_bad_payload():
    assert score_number_claims(None) is None
    assert score_number_claims({"items": [{"verdict": "maybe"}]}) is None
    parsed = score_number_claims({
        "items": [{
            "written": "3.33", "verdict": "supported", "expr": "E1 / E2",
            "quote": "", "meaning_ok": True,
        }],
    })
    assert parsed is not None and parsed[0]["expr"] == "E1 / E2"
    assert score_number_claims({
        "items": [{"written": "3.33", "verdict": "supported", "expr": "E1 / E2", "quote": ""}],
    }) is None


def test_a_partial_judge_reply_is_asked_once_more():
    answers = [
        {"items": []},
        {"items": [_claim("3.33", "supported", "E1 / E2")]},
    ]
    calls = {"n": 0}

    async def call(system, user):
        del system, user
        calls["n"] += 1
        return answers.pop(0)

    result = asyncio.run(judge_pending_numbers("单均 3.33。", "E1 = 10\nE2 = 3", ["3.33"], call))
    assert calls["n"] == 2
    assert result is not None and result[0]["written"] == "3.33"


def test_qwen_number_fallback_uses_json_object():
    from report_judge import NUMBER_SCHEMA

    from backend.llm.calls import _qwen_schema

    posted = _qwen_schema(NUMBER_SCHEMA)
    assert posted is not None
    assert posted["type"] == "json_schema"
    assert posted["json_schema"]["strict"] is True
    assert _qwen_schema({"type": "json_object"}) == {"type": "json_object"}


def test_pending_numbers_are_not_sent_when_the_list_is_empty():
    calls = {"n": 0}

    async def call(system, user):
        del system, user
        calls["n"] += 1
        return {"items": []}

    result = asyncio.run(judge_pending_numbers("正文", "E1 = 1", [], call))
    assert result == []
    assert calls["n"] == 0


def test_hard_fail_does_not_call_the_model():
    calls = {"n": 0}

    async def call(system, user):
        del system, user
        calls["n"] += 1
        return {}

    result = asyncio.run(judge_run({"question": "月报"}, False, call))
    assert result == {"hard_pass": False, "faith": None, "quality": None}
    assert calls["n"] == 0


def test_veto_is_confirmed_only_when_the_second_pass_also_finds_one():
    answers = [
        {"claims": [{"quote": "上升", "type": "direction", "verdict": "contradicted"}], "checklist": {}},
        {"claims": [{"quote": "上升", "type": "direction", "verdict": "supported"}], "checklist": {}},
        {
            "coverage": {"score": 2, "quote": ""},
            "insight": {"score": 1, "quote": ""},
            "actionable": {"score": 1, "quote": ""},
            "readability": {"score": 2, "quote": ""},
        },
    ]

    async def call(system, user):
        del system, user
        return answers.pop(0)

    result = asyncio.run(judge_run({"question": "月报", "evidence": {}, "charts": [], "report_text": "上升"}, True, call))
    assert result["faith"]["critical"]
    assert result["faith"]["confirmed"] is False
    assert result["quality"]["total"] == 6
