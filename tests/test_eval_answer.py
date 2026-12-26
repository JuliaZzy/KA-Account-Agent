"""固定材料离线校验 ANSWER 题库和评分器，不发送真实模型请求。"""

import json
from argparse import Namespace

from eval.answer import CASES
from eval.answer.build import build_cases
from eval.answer.run import run
from eval.answer.score import run_checks, score, selftest


def test_answer_cases_match_builder_and_detect_bad_replies():
    cases = build_cases()
    assert cases == [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines()]
    assert len({case["id"] for case in cases}) == len(cases)
    assert selftest(cases) == 0


def test_answer_dry_run_counts_control_separately(tmp_path):
    output = tmp_path / "sample" / "answers.jsonl"
    run(Namespace(cases=CASES, only=None, adapter=None, canned="good", out=output, repeats=3))
    results = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    cases = build_cases()
    assert len(results) == len(cases)
    count = sum(not case["expect_fail"] for case in cases)
    controls = len(cases) - count
    assert controls > 0
    assert score(cases, results) == (count, count, controls, controls)


def test_empty_result_allows_zero_only_when_actually_sent():
    case = {"user_message": "采购金额多少？", "materials": "", "checks": []}
    for sent, answer, expected in [
        ('{"no_matching_records": true}', "采购金额为 0。", True),
        ('{"named_period_empty": true}', "采购金额为 0。", True),
        ('{"no_matching_records": false}', "采购金额为 0。", False),
        ('{"no_matching_records": true}', "采购金额为 10。", False),
    ]:
        checks = {name: ok for name, ok, _ in run_checks(case, answer, sent)}
        assert checks["numbers_grounded"] is expected
