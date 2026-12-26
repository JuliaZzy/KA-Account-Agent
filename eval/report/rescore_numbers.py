"""用已保存的月报轨迹重评题库里的 report_numbers 检查，不重新生成月报。

缺正文或 E 编号表的样本记为 n/a。只有代码无法直接核实的数字才调用 Qwen 出算式，再由代码复算。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from backend.report.check import longest_number_table, meaning_warnings, numbers_pending, score_number_issues
from eval.chat import CASES, read_rows
from eval.paths import prepare_output
from eval.report import RESULTS
from eval.report.evaluate import collect_evidence
from eval.report.judge import judge_pending_numbers


def _raw_path(row: dict, raw_dir: Path) -> Path:
    return raw_dir / f"{row['id']}-{row['repeat']}.json"


async def _one(row: dict, raw_dir: Path) -> dict:
    raw_path = _raw_path(row, raw_dir)
    raw = json.loads(raw_path.read_text(encoding="utf-8")) if raw_path.is_file() else {}
    evidence = collect_evidence(raw, row.get("report_evidence")) or ""
    body = row.get("report_body") or ""
    table = longest_number_table(evidence)
    sample = {"id": row["id"], "repeat": row["repeat"], "table_lines": len(table.splitlines())}
    # 没有可核对的正文或编号表时，待核数字也会是空列表，不能据此判通过。
    has_body = isinstance(body, str) and bool(body.strip())
    if not has_body or not table:
        return {
            **sample,
            "pending": [],
            "claims": None,
            "meaning_warn": [],
            "error": "missing_number_table" if has_body else "missing_report_body",
            "fail": [],
            "pass": None,
            "status": "n/a",
        }
    pending = numbers_pending(body, evidence)
    claims = None
    error = None
    if pending:
        try:
            claims = await judge_pending_numbers(
                body,
                table,
                [raw_number for _section, raw_number, _cited in pending],
            )
        except Exception as exc:
            error = exc.__class__.__name__
            claims = None
        if claims is None and error is None:
            error = "judge_parse_failed"
    issues = score_number_issues(body, evidence, claims)
    return {
        **sample,
        "pending": [raw_number for _section, raw_number, _cited in pending],
        "claims": claims,
        "meaning_warn": meaning_warnings(claims),
        "error": error,
        "fail": [item["description"] for item in issues],
        "pass": not issues,
        "status": "fail" if issues else "pass",
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--raw-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=RESULTS / "numbers.jsonl")
    args = parser.parse_args()
    case_ids = {
        case["id"]
        for case in read_rows(args.cases)
        if any(check.get("type") == "report_numbers" for check in case.get("checks") or [])
    }
    rows = [row for row in read_rows(args.results) if row["id"] in case_ids]
    if not rows:
        parser.error("结果里没有需要检查 report_numbers 的题目，请核对题库和输入文件")
    if any(row.get("repeat") is None for row in rows):
        parser.error("月报结果缺少 repeat，无法匹配原始轨迹")
    # 在调用模型之前检查输出路径，避免把重评结果写回同批原始轨迹。
    raw_paths = (_raw_path(row, args.raw_dir) for row in rows)
    try:
        out = prepare_output(args.out, args.cases, args.results, *raw_paths)
    except ValueError as exc:
        parser.error(str(exc))
    scored = [await _one(row, args.raw_dir) for row in rows]
    out.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in scored), encoding="utf-8")
    passed = sum(item["pass"] is True for item in scored)
    missing = sum(item["pass"] is None for item in scored)
    print(f"pass {passed}/{len(scored) - missing}, n/a {missing}")
    for item in scored:
        if item["pass"]:
            continue
        print(
            f"{item['id']}#{item['repeat']} {item['status']} pending={item['pending']} "
            f"error={item['error']} fail={item['fail']}"
        )


if __name__ == "__main__":
    asyncio.run(main())
