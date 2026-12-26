"""离线验证新检出的目录布局、命令行输出和输入文件保护。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from eval import answer, chat, report
from eval.answer import run as answer_run
from eval.paths import DEMO_DIR, EVAL_DIR, RESULTS_DIR, prepare_output
from scripts import evaluation_metrics, load_test_chat


def test_default_paths_do_not_depend_on_launch_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = Path(__file__).resolve().parents[1]
    assert root / "eval/results" == RESULTS_DIR
    assert chat.RESULTS == RESULTS_DIR / "chat"
    assert answer.RESULTS == RESULTS_DIR / "answer/answers.jsonl"
    assert report.RESULTS == RESULTS_DIR / "report"
    assert load_test_chat.RESULTS_DIR == RESULTS_DIR
    assert chat.CASES.is_file() and answer.CASES.is_file()
    assert prepare_output("batch/custom.jsonl") == Path("batch/custom.jsonl")
    assert (tmp_path / "batch").is_dir()


def test_cli_in_clean_checkout_without_results_or_local_pdfs(tmp_path):
    """只复制可提交的输入，从仓库目录外执行默认构建校验与固定回答回放。"""
    checkout = tmp_path / "checkout"
    shutil.copytree(EVAL_DIR, checkout / "eval", ignore=shutil.ignore_patterns("results", "__pycache__"))
    demo = checkout / "fixtures/demo"
    demo.mkdir(parents=True)
    for source in DEMO_DIR.glob("*.md"):
        shutil.copyfile(source, demo / source.name)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(checkout), str(EVAL_DIR.parent)))}

    def run(*args):
        subprocess.run([sys.executable, "-m", *args], cwd=tmp_path, env=env, check=True, timeout=60)

    run("eval.chat.build", "--check")
    run("eval.answer.build", "--check")
    assert not (checkout / "eval/results").exists()
    run("eval.answer.run", "--canned", "good")
    run("eval.answer.score")
    generated = checkout / "eval/results/answer/answers.jsonl"
    assert len(generated.read_text().splitlines()) == len(answer.CASES.read_text().splitlines())
    assert not (tmp_path / "eval").exists()


def test_answer_refuses_a_second_name_for_the_same_case_file(tmp_path, monkeypatch):
    cases = tmp_path / "cases.jsonl"
    cases.write_bytes(answer.CASES.read_bytes())
    output = tmp_path / "alias.jsonl"
    output.hardlink_to(cases)
    monkeypatch.setattr(sys, "argv", ["run", "--cases", str(cases), "--out", str(output), "--canned", "good"])
    with pytest.raises(SystemExit) as error:
        answer_run.main()
    assert error.value.code == 2
    assert cases.read_bytes() == answer.CASES.read_bytes()


def test_load_test_and_metrics_use_same_output_tree(tmp_path, monkeypatch):
    async def sample(_args):
        return {
            "results": [{"completed": True, "total_ms": 1000}],
            "summary": {
                "completed": 1, "submitted": 1, "completion_rate": 100, "route_fallback": 0,
                "completed_p50_seconds": 1, "completed_p95_seconds": 1, "completed_p99_seconds": None,
            },
        }

    results = tmp_path / "eval/results"
    monkeypatch.setattr(load_test_chat, "RESULTS_DIR", results)
    monkeypatch.setattr(load_test_chat, "run", sample)
    monkeypatch.setattr(sys, "argv", ["load", "--partnership-id", "p", "--user-id", "u"])
    assert load_test_chat.main() == 0
    raw = results / "load-test-result.json"
    out = results / "smoke/summary.json"
    monkeypatch.setattr(sys, "argv", ["metrics", "--load-json", str(raw), "--output", str(out)])
    assert evaluation_metrics.main() == 0
    assert json.loads(out.read_text())["load_test"]["completed"] == 1
    monkeypatch.setattr(sys, "argv", ["metrics", "--load-json", str(raw), "--output", str(raw)])
    with pytest.raises(SystemExit) as error:
        evaluation_metrics.main()
    assert error.value.code == 2
    assert "results" in json.loads(raw.read_text())
