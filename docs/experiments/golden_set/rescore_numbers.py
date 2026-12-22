#!/usr/bin/env python3
"""用已经跑完的月报轨迹重评数字关，不重新生成月报。

代码先按写作时的 E 编号表放行。放行不了的数字才调用 Qwen 出算式，再由代码复算。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_HERE = Path(__file__).resolve().parent
for entry in (str(_ROOT), str(_HERE)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from backend.report.check import longest_number_table, meaning_warnings, numbers_pending, score_number_issues
from report_eval import collect_evidence
from report_judge import judge_pending_numbers

_EXPORTS = _ROOT / "docs/experiments/exports/report-judge"


def _load_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def _one(row: dict, raw_dir: Path) -> dict:
    raw_path = raw_dir / f"{row['id']}-{row['repeat']}.json"
    raw = json.loads(raw_path.read_text(encoding="utf-8")) if raw_path.is_file() else {}
    evidence = collect_evidence(raw, row.get("report_evidence")) or ""
    body = row.get("report_body") or ""
    pending = numbers_pending(body, evidence)
    claims = None
    error = None
    if pending:
        try:
            claims = await judge_pending_numbers(
                body, longest_number_table(evidence), [raw_number for _section, raw_number, _cited in pending],
            )
        except Exception as exc:
            error = exc.__class__.__name__
            claims = None
        if claims is None and error is None:
            error = "judge_parse_failed"
    issues = score_number_issues(body, evidence, claims)
    return {
        "id": row["id"],
        "repeat": row["repeat"],
        "table_lines": longest_number_table(evidence).count("\n") + 1 if longest_number_table(evidence) else 0,
        "pending": [raw_number for _section, raw_number, _cited in pending],
        "claims": claims,
        "meaning_warn": meaning_warnings(claims),
        "error": error,
        "fail": [item["description"] for item in issues],
        "pass": not issues,
    }


async def main() -> None:
    source = _EXPORTS / "b2-report-wired.jsonl"
    raw_dir = _EXPORTS / "raw-wired"
    rows = _load_rows(source)
    scored = [await _one(row, raw_dir) for row in rows]
    out = _EXPORTS / "b2-report-rescored.jsonl"
    out.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in scored), encoding="utf-8")
    passed = [item for item in scored if item["pass"]]
    print(f"pass {len(passed)}/{len(scored)}")
    for item in scored:
        if item["pass"]:
            continue
        print(
            f"{item['id']}#{item['repeat']} pending={item['pending']} "
            f"error={item['error']} fail={item['fail']}"
        )


if __name__ == "__main__":
    asyncio.run(main())
