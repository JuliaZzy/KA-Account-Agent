"""对 rpt-01 到 rpt-09 跑 Qwen judge。硬检查没过的运行不调用模型。

通过数仍由 eval.chat.score 的硬检查决定。本脚本把忠实度和质量写进结果。
JUDGE_ENFORCE 仍是 False 时，这些分数不拦回归。

  ./dev py -m eval.report.judge_reports --results eval/results/chat/pre.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import defaultdict

from eval.chat import CASES, read_rows
from eval.chat.score import run_check
from eval.paths import prepare_output
from eval.report import RESULTS
from eval.report.judge import JUDGE_ENFORCE, build_packet, gate, judge_run


def _hard_pass(case: dict, result: dict) -> bool:
    result = dict(result, _input=case.get("input") or "")
    states = [run_check(check, result) for check in case.get("checks") or [] if check.get("hard")]
    return bool(states) and all(state == "pass" for state in states)


def _packet(case: dict, result: dict) -> dict:
    packet = result.get("judge_packet")
    if isinstance(packet, dict) and packet.get("report_text"):
        return packet
    return build_packet(
        run_id=f"{result.get('id')}#{result.get('repeat')}",
        question=case.get("input") or "",
        report_text=result.get("report_body") or result.get("answer") or "",
        evidence_text=result.get("report_evidence") or "",
        charts=result.get("charts") or [],
    )


async def _judge_all(cases: dict[str, dict], rows: list[dict], *, anyway: bool = False) -> None:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for result in rows:
        case_id = str(result.get("id") or "")
        if not case_id.startswith("rpt-"):
            continue
        case = cases.get(case_id)
        if case is None:
            continue
        passed = _hard_pass(case, result)
        if not passed and not anyway:
            result["judge"] = {"hard_pass": False, "faith": None, "quality": None}
            print(f"{case_id}#{result.get('repeat')} hard fail, skip judge", flush=True)
        else:
            result["judge"] = await judge_run(_packet(case, result), passed, anyway=anyway)
            faith = (result["judge"].get("faith") or {}).get("score")
            quality = result["judge"].get("quality") or {}
            total = quality.get("total") if isinstance(quality, dict) else None
            print(
                f"{case_id}#{result.get('repeat')} faith={faith} quality={total}/8",
                flush=True,
            )
        grouped[case_id].append(result["judge"])
    summary = gate(grouped)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    if JUDGE_ENFORCE:
        print("JUDGE_ENFORCE is on")
    else:
        print("JUDGE_ENFORCE is off; problems are recorded and do not fail the regression")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", default=CASES)
    parser.add_argument("--results", required=True)
    parser.add_argument("--out", default=RESULTS / "judged.jsonl")
    args = parser.parse_args()
    cases = {row["id"]: row for row in read_rows(args.cases)}
    rows = read_rows(args.results)
    try:
        out = prepare_output(args.out, args.cases, args.results)
    except ValueError as exc:
        parser.error(str(exc))
    asyncio.run(_judge_all(cases, rows))
    with out.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
