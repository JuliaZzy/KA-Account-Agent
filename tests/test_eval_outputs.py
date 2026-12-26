"""离线检查评测后处理脚本的输出目录和输入保护。"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from eval.chat import CASES, read_rows, recost, score, summarize
from eval.paths import RESULTS_DIR
from eval.report import judge_reports, rescore_numbers


@pytest.fixture
def batch(tmp_path, monkeypatch):
    """只写临时结果，省略图表让硬检查失败，评审无需调用模型。"""
    monkeypatch.chdir(tmp_path)
    row = {
        "id": "rpt-01",
        "repeat": 1,
        "category": "report",
        "seconds": 2,
        "answer": "见月报",
        "report_body": "本月有销售记录。",
        "report_evidence": {"rows": [{"amount": 123}]},
    }
    path = tmp_path / "pre.jsonl"
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return path


def test_emit_judge_creates_nested_output_from_another_working_directory(batch, monkeypatch):
    out = Path("nested/report/prompts.jsonl")
    with batch.open("a", encoding="utf-8") as handle:
        handle.write('{"id":"rpt-08","repeat":1}\n')
    args = ["score", "--results", batch.name, "--split", "core", "--emit-judge", str(out)]
    monkeypatch.setattr(sys, "argv", args)
    score.main()
    [prompt] = read_rows(out)
    assert (prompt["id"], prompt["repeat"]) == ("rpt-01", 1)
    assert "本月有销售记录。" in prompt["prompt"] and "123" in prompt["prompt"]


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("pre", {"any", "pre_contract"}),
        ("pre_contract", {"any", "pre_contract"}),
        ("post", {"post_contract"}),
        ("post_contract", {"post_contract"}),
        ("ingest", {"ingest"}),
        ("ingest-check", {"ingest"}),
        ("any", {"any"}),
    ],
)
def test_scoring_selects_the_same_phases_as_collection(tmp_path, monkeypatch, capsys, phase, expected):
    phases = ["any", "pre_contract", "post_contract", "ingest"]
    check = {"type": "text_contains_all", "hard": True, "values": ["通过"]}
    cases = [{"id": p, "phase": p, "category": "sample", "checks": [check]} for p in phases]
    results = [{"id": p, "answer": "未达标" if p == "post_contract" else "通过"} for p in phases]
    monkeypatch.chdir(tmp_path)
    Path("cases.jsonl").write_text("\n".join(map(json.dumps, cases)), encoding="utf-8")
    Path("results.jsonl").write_text("\n".join(map(json.dumps, results)), encoding="utf-8")
    args = ["score", "--cases", "cases.jsonl", "--results", "results.jsonl", "--phase", phase]
    monkeypatch.setattr(sys, "argv", args)
    score.main()
    text = capsys.readouterr().out
    assert {p for p in phases if f"  {p:10s} " in text} == expected
    if "post_contract" in expected:
        assert "FAILED: ['post_contract']" in text


@pytest.mark.parametrize("args", [["--phase", "post"], ["--split", "heldout"]])
def test_score_rejects_filters_that_match_no_results(batch, monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["score", "--results", batch.name, *args])
    with pytest.raises(SystemExit) as error:
        score.main()
    assert error.value.code == 2
    assert "FAILED: none" not in capsys.readouterr().out


def test_judge_creates_default_report_output_without_modifying_chat_results(batch, monkeypatch):
    assert judge_reports.RESULTS == RESULTS_DIR / "report"
    out = batch.parent / "results" / "report"
    monkeypatch.setattr(judge_reports, "RESULTS", out)
    monkeypatch.setattr(sys, "argv", ["judge_reports", "--results", batch.name])
    judge_reports.main()
    [row] = read_rows(out / "judged.jsonl")
    assert row.pop("judge")["hard_pass"] is False
    assert [row] == read_rows(batch)


def test_rescore_reads_matching_trace_and_creates_default_report_output(batch, monkeypatch):
    assert rescore_numbers.RESULTS == RESULTS_DIR / "report"
    out = batch.parent / "results" / "report"
    monkeypatch.setattr(rescore_numbers, "RESULTS", out)
    raw = batch.with_name("pre-raw")
    raw.mkdir()
    (raw / "rpt-01-1.json").write_text('{"evidence_lines": "E1 = 123  (amount)"}', encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["rescore_numbers", "--results", batch.name, "--raw-dir", raw.name])
    asyncio.run(rescore_numbers.main())
    [row] = read_rows(out / "numbers.jsonl")
    assert (row["id"], row["repeat"], row["table_lines"]) == ("rpt-01", 1, 1)
    assert row["pending"] == [] and row["error"] is None
    assert row["pass"] is True


def test_rescore_skips_charts_and_reports_incomplete_evidence_separately(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cases = [
        {"id": "rpt-chart", "checks": [{"type": "chart_values"}]},
        {"id": "monthly", "checks": [{"type": "report_numbers"}]},
    ]
    evidence = "E1 = 123  (amount)"
    rows = [
        {"id": "rpt-chart", "repeat": 1},
        {"id": "monthly", "repeat": 1, "report_body": " ", "report_evidence": evidence},
        {"id": "monthly", "repeat": 2, "report_body": "金额 123.00", "report_evidence": {"rows": [{"n": 123}]}},
        {"id": "monthly", "repeat": 3, "report_body": "金额 123.00", "report_evidence": evidence},
    ]
    Path("cases.jsonl").write_text("\n".join(map(json.dumps, cases)), encoding="utf-8")
    Path("results.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    args = [
        "rescore_numbers", "--cases", "cases.jsonl", "--results", "results.jsonl",
        "--raw-dir", "raw", "--out", "replay/numbers.jsonl",
    ]
    monkeypatch.setattr(sys, "argv", args)
    asyncio.run(rescore_numbers.main())
    scored = read_rows("replay/numbers.jsonl")
    assert [(r["repeat"], r["status"], r["pass"], r["error"]) for r in scored] == [
        (1, "n/a", None, "missing_report_body"),
        (2, "n/a", None, "missing_number_table"),
        (3, "pass", True, None),
    ]
    assert "pass 1/1, n/a 2" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("module", "args", "target"),
    [
        (score, ["--cases", "cases.jsonl", "--emit-judge"], "cases.jsonl"),
        (score, ["--emit-judge"], "pre.jsonl"),
        (summarize, ["second.jsonl", "--out"], "second.jsonl"),
        (judge_reports, ["--out"], "pre.jsonl"),
        (rescore_numbers, ["--cases", "cases.jsonl", "--raw-dir", "raw", "--out"], "cases.jsonl"),
        (rescore_numbers, ["--raw-dir", "raw", "--out"], "pre.jsonl"),
        (rescore_numbers, ["--raw-dir", "raw", "--out"], "raw/rpt-01-1.json"),
    ],
)
def test_postprocessing_refuses_to_overwrite_inputs(batch, monkeypatch, module, args, target):
    Path("cases.jsonl").write_bytes(CASES.read_bytes())
    Path("second.jsonl").write_bytes(batch.read_bytes())
    Path("raw").mkdir()
    Path("raw/rpt-01-1.json").write_text("{}", encoding="utf-8")
    original = Path(target).read_bytes()
    monkeypatch.setattr(sys, "argv", [module.__name__, "--results", batch.name, *args, target])
    with pytest.raises(SystemExit) as error:
        if module is rescore_numbers:
            asyncio.run(module.main())
        else:
            module.main()
    assert error.value.code == 2
    assert Path(target).read_bytes() == original


def test_recost_still_accepts_multiple_positional_files(batch, monkeypatch, capsys):
    other = batch.with_name("second.jsonl")
    call = {"provider": "fake", "model": "test", "prompt_tokens": 50, "cost_cny": 0.1}
    other.write_text(json.dumps({"category": "report", "ledger": {"calls": [call]}}), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["recost", batch.name, other.name])
    recost.main()
    output = capsys.readouterr().out
    assert f"{batch.name}: 缺少逐次调用记录 1/1" in output
    assert f"{other.name}: 1 runs  recorded ¥0.10000/run" in output
