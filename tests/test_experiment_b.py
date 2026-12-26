"""离线核对采集路径、合同导入身份、OCR 用量和账本完整性。"""

from __future__ import annotations

import asyncio
import json
import sys
from functools import partial
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from backend.app import create_app
from backend.llm import FakeLLM
from eval.chat import run as run_golden
from eval.chat import summarize as summarize_golden
from eval.paths import DEMO_DIR


def test_b_ledger_reads_ocr_usage_and_purpose(db, monkeypatch):
    from backend.documents import load_pages

    monkeypatch.setenv("GLM_API_KEY", "test-key")
    monkeypatch.setenv("GLM_BASE_URL", "https://ocr.example/layout_parsing")
    async def parsed(*_args, **_kwargs):
        return {"md_results": "Agreement", "usage": {"prompt_tokens": 40000, "completion_tokens": 10000}}

    monkeypatch.setattr("backend.llm.client.GLMOCRClient.parse", parsed)
    run = db.create_inline_contract_run("dist-1", "u-a", "agreement.pdf")
    asyncio.run(load_pages("agreement.pdf", b"%PDF", db=db, run_id=run["id"]))
    db.transition_run("dist-1", run["id"], "succeeded")

    ledger, _ = run_golden.ledger(db, run["id"])
    assert ledger["model_calls"] == 1
    assert ledger["prompt_tokens"] == 40000 and ledger["completion_tokens"] == 10000
    assert ledger["cost_cny"] == 0.01 and ledger["unknown_usage_calls"] == 0
    assert ledger["calls"][0]["purpose"] == "document.ocr"


def test_b_summary_keeps_imports_separate_and_marks_incomplete_cost(tmp_path, monkeypatch):
    cases = [
        {"id": "chat", "phase": "pre_contract", "category": "contract"},
        {"id": "import", "phase": "ingest", "category": "contract"},
        {"id": "old", "phase": "ingest", "category": "contract"},
    ]
    ledger = {
        "model_calls": 1, "model_seconds_sum": 2, "prompt_tokens": 40000,
        "completion_tokens": 10000, "cost_cny": 0.01, "model_failures": 0,
        "unknown_usage_calls": 1, "calls": [],
    }
    rows = [
        {"id": "chat", "answer": "ok", "seconds": 3},
        {"id": "import", "contract_id": "ct-1", "upload_seconds": 8, "ledger": ledger},
        {"id": "old", "contract_id": "ct-2", "upload_seconds": 9},
    ]
    case_file, result_file, out = tmp_path / "cases.jsonl", tmp_path / "results.jsonl", tmp_path / "out.json"
    case_file.write_text("\n".join(map(json.dumps, cases)))
    result_file.write_text("\n".join(map(json.dumps, rows)))
    monkeypatch.setattr(sys, "argv", ["summary", "--cases", str(case_file), "--results", str(result_file),
                                      "--out", str(out)])
    summarize_golden.main()
    summary = json.loads(out.read_text())
    assert summary["overall"]["runs"] == 1
    assert summary["overall"]["cost_cny_total"] is None
    imports = summary["contract_import"]["overall"]
    assert imports["runs"] == 2 and imports["latency_seconds"]["n"] == 2
    assert imports["known_cost_cny_all_runs"] == 0.01
    assert imports["missing_ledger_samples"] == 1 and imports["unknown_usage_calls"] == 1
    assert imports["cost_complete"] is False


def test_b_summary_counts_failed_import_spend_and_legacy_ledgers():
    ledger = {
        "model_calls": 1, "model_seconds_sum": 2, "prompt_tokens": 10,
        "completion_tokens": 5, "cost_cny": 0.2, "model_failures": 0, "calls": [],
    }
    stats = summarize_golden.group_stats([
        {"error": "extraction failed", "upload_seconds": 2, "ledger": ledger},
    ], ingest=True)
    assert stats["succeeded"] == 0 and stats["cost_cny_total"] is None
    assert stats["known_cost_cny_all_runs"] == 0.2
    assert stats["legacy_ledger_samples"] == 1 and not stats["cost_complete"]


@pytest.mark.parametrize(
    ("scope_user", "users", "expected"),
    [
        (None, None, "user-liancai-chen"),
        (None, " u-b, u-c ", "u-b"),
        ("u-a", "u-b,u-c", "u-a"),
    ],
)
def test_b_import_uses_http_run_id_to_collect_ledger(db, monkeypatch, tmp_path, scope_user, users, expected):
    from backend.documents import load_pages

    db.upsert_user(expected, "dist-1", "测试用户")
    monkeypatch.setenv("GLM_API_KEY", "test-key")
    monkeypatch.setenv("GLM_BASE_URL", "https://ocr.example/layout_parsing")

    async def parsed(*_args, **_kwargs):
        return {"md_results": "Agreement", "usage": {"prompt_tokens": 40000, "completion_tokens": 10000}}

    monkeypatch.setattr("backend.llm.client.GLMOCRClient.parse", parsed)
    run = db.create_inline_contract_run("dist-1", expected, "agreement.pdf")
    asyncio.run(load_pages("agreement.pdf", b"%PDF", db=db, run_id=run["id"]))
    db.transition_run("dist-1", run["id"], "succeeded")
    pdf = tmp_path / "agreement.pdf"
    pdf.write_bytes(b"%PDF")
    cases = tmp_path / "cases.jsonl"
    cases.write_text(json.dumps({"id": "con-1", "phase": "ingest", "category": "contract",
                                 "scope": {"partnership_id": "ps-1", "user_id": scope_user}}))
    monkeypatch.setitem(run_golden.AGREEMENTS, "ps-1", pdf)
    reads = iter([None, {"contract": {"status": "active"}}])
    monkeypatch.setattr(run_golden, "read_contract", lambda *_args: next(reads))
    args = SimpleNamespace(cases=str(cases), only=None, phase="ingest", inproc=False, base_url="http://test")
    if users is not None:
        args.liancai_users = users

    # 让真实路由解析表单并鉴权。只替换模型和归档，避免漏传用户时模拟接口仍然返回成功。
    async def ingest(_db, _llm, **kwargs):
        assert kwargs["user_id"] == expected
        assert kwargs["data"] == b"%PDF" and kwargs["title"] == "agreement"
        return SimpleNamespace(
            contract=SimpleNamespace(id="ct-1", title="agreement"), ingestion_run_id=run["id"],
            terms=SimpleNamespace(discount_rules=[]), derived_rules=[], skipped=[],
        )

    router = import_module("backend.router.contract_router")
    monkeypatch.setattr(router, "deepseek_client", FakeLLM)
    monkeypatch.setattr(router, "read_and_ingest", ingest)

    async def collect():
        transport = httpx.ASGITransport(app=create_app(db=db, llm=FakeLLM()))
        async with httpx.AsyncClient(transport=transport) as client:
            return await run_golden.main_async(args, client=client, db=db)

    rows = asyncio.run(collect())
    assert rows[0]["upload_status"] == 200, rows[0]
    assert rows[0]["user_id"] == expected
    assert rows[0]["run_id"] == run["id"]
    assert rows[0]["ledger"]["cost_cny"] == 0.01
    assert rows[0]["ledger"]["calls"][0]["purpose"] == "document.ocr"


def test_ingest_rotation_respects_partnership():
    args = SimpleNamespace(liancai_users="u-a, u-b")
    assert run_golden._case_user({"scope": {"partnership_id": "ps-liancai-13"}}, 1, args) == "u-b"
    assert run_golden._case_user({"scope": {"partnership_id": "ps-haina-01"}}, 1, args) == "user-haina-wu"


def test_chat_output_paths_follow_the_selected_batch(db, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert DEMO_DIR.is_absolute()
    assert all(p.parent == DEMO_DIR and p.suffix == ".pdf" for p in run_golden.AGREEMENTS.values())
    monkeypatch.setattr(run_golden, "RESULTS", tmp_path / "eval/results/chat")
    monkeypatch.setattr("backend.db.Database", lambda: db)

    run = db.create_inline_contract_run("dist-1", "u-a", "agreement.pdf")
    db.transition_run("dist-1", run["id"], "succeeded")
    responses = {
        "/api/sessions": {"id": "s-test"},
        "/api/sessions/s-test/message": {"run_id": run["id"]},
        "/api/sessions/s-test": {"history": [{"role": "assistant", "content": "测试回答"}]},
        f"/api/runs/{run['id']}/trace": {"steps": []},
    }

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=responses[request.url.path]))
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    for options, result, raw in [
        ([], "eval/results/chat/pre.jsonl", "eval/results/chat/pre-raw"),
        (["--out", "batch/run.jsonl"], "batch/run.jsonl", "batch/run-raw"),
        (["--out", "custom/run.jsonl", "--raw-dir", "trace"], "custom/run.jsonl", "trace"),
    ]:
        monkeypatch.setattr(sys, "argv", ["run", "--phase", "pre", "--only", "t2s-01", "--repeats", "1", *options])
        assert run_golden.main() == 0
        assert json.loads(Path(result).read_text())["answer"] == "测试回答"
        assert json.loads((Path(raw) / "t2s-01-1.json").read_text())["trace"] == {"steps": []}


def test_reject_overwriting_chat_cases_before_collection(monkeypatch, tmp_path):
    cases = tmp_path / "cases.jsonl"
    cases.write_text("[]")
    monkeypatch.setattr(sys, "argv", ["run", "--phase", "pre", "--cases", str(cases), "--out", str(cases)])
    monkeypatch.setattr("backend.db.Database", lambda: pytest.fail("不应开始采集"))
    with pytest.raises(SystemExit) as error:
        run_golden.main()
    assert error.value.code == 2 and cases.read_text() == "[]"
