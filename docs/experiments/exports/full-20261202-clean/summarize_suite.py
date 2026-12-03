"""汇总当前快照与历史基线；缺失结果保持缺失，失败结果不覆盖。"""

import importlib.util
import json
import math
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET


OUT = Path(__file__).resolve().parent
ROOT = OUT.parents[3]
EXPORTS = OUT.parent
spec = importlib.util.spec_from_file_location("golden_scorer", ROOT / "docs/experiments/golden_set/score_golden.py")
scorer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scorer)
cases = {case["id"]: case for case in (json.loads(line) for line in
         (ROOT / "docs/experiments/golden_set/golden_all_v2.jsonl").read_text().splitlines())}


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def pct(values, p):
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)] if values else None


def assess(row):
    case = cases[row["id"]]
    checks = [{"type": check["type"], "status": scorer.run_check(check, row)}
              for check in case["checks"] if check.get("hard")]
    statuses = [check["status"] for check in checks]
    status = "n/a" if "n/a" in statuses else "pass" if all(s == "pass" for s in statuses) else "fail"
    return {"id": row["id"], "repeat": row.get("repeat"), "category": case["category"],
            "run_id": row.get("run_id"), "hard_status": status, "error": row.get("error"), "checks": checks}


def stats(rows):
    evaluated = [assess(row) for row in rows]
    successes = [row for row in rows if not row.get("error") and (
        row.get("answer") is not None or row.get("contract_id") or row.get("contract_extraction") is not None)]
    seconds = [row.get("seconds", row.get("upload_seconds")) for row in successes
               if row.get("seconds", row.get("upload_seconds")) is not None]
    ledgers = [row["ledger"] for row in rows if row.get("ledger")]
    by_category = defaultdict(Counter)
    for row in evaluated:
        by_category[row["category"]]["total"] += 1
        by_category[row["category"]]["pass" if row["hard_status"] == "pass" and not row["error"] else "not_pass"] += 1
    return {"total": len(rows), "completed": len(successes), "hard_pass": sum(
                row["hard_status"] == "pass" and not row["error"] for row in evaluated),
            "hard_na": sum(row["hard_status"] == "n/a" for row in evaluated),
            "client_errors": sum(bool(row.get("error")) for row in rows),
            "timeouts": sum(row.get("error") == "client_timeout" for row in rows),
            "p50_seconds": pct(seconds, .5), "p95_seconds": pct(seconds, .95) if len(seconds) >= 20 else None,
            "p99_seconds": pct(seconds, .99) if len(seconds) >= 300 else None,
            "recorded_cost_cny": round(sum(ledger.get("cost_cny", 0) for ledger in ledgers), 6),
            "prompt_tokens": sum(ledger.get("prompt_tokens", 0) for ledger in ledgers),
            "completion_tokens": sum(ledger.get("completion_tokens", 0) for ledger in ledgers),
            "model_failures": sum(ledger.get("model_failures", 0) for ledger in ledgers),
            "missing_ledgers": len(rows) - len(ledgers), "by_category": dict(by_category),
            "legacy_ledgers": sum("unknown_usage_calls" not in ledger for ledger in ledgers),
            "unknown_usage_calls": sum(ledger.get("unknown_usage_calls", 0) for ledger in ledgers),
            "details": evaluated}


load_baselines = {"s1": "load-test-smoke-10-r2", "s2": "load-test-smoke-s2-20",
                  "s3": "load-test-smoke-s3-50-r3-eventloop",
                  "s4-r1": "load-test-smoke-s4-r1-single-30", "s4-r2": "load-test-smoke-s4-r2-multi-30",
                  "s4-r3": "load-test-smoke-s4-r3-single-30", "a1": "load-test-greeting-a1-50-r2",
                  "a2": "load-test-greeting-a2-500", "a3": "load-test-greeting-a3-2000-r3"}
load_baselines.update({"a2-r2": "load-test-greeting-a2-500", "a3-r2": "load-test-greeting-a3-2000-r3"})
loads = {}
for name, baseline in load_baselines.items():
    path = OUT / f"{name}.json"
    if path.exists():
        old = EXPORTS / f"{baseline}.json"
        current = json.loads(path.read_text())
        loads[name] = {"current": current["summary"], "workload": current["workload"],
                       "server_statuses": dict(Counter(row.get("final_server_status", "unknown") for row in current["results"])),
                       "follow_up": current.get("follow_up"),
                       "baseline_source": str(old.relative_to(ROOT)),
                       "baseline": json.loads(old.read_text())["summary"] if old.exists() else None}
        final = OUT / f"{name}-final-snapshot.json"
        if final.exists():
            loads[name]["final_snapshot"] = json.loads(final.read_text())

groups = {}
domain_progress = json.loads((OUT / "domain-progress.json").read_text()) if (OUT / "domain-progress.json").exists() else []
for group, names in {
    "core": ["golden-core-pre", "golden-core-contract-readback", "golden-core-post"],
    "core_chat": ["golden-core-pre", "golden-core-post"],
    "core_contract_readback": ["golden-core-contract-readback"],
    "dev": ["golden-dev"], "heldout": ["golden-heldout"],
    "b2": ["b2-text2sql", "b2-report", "b2-po-pre", "b2-po-post", "b2-contract"],
    "b2_text2sql": ["b2-text2sql"], "b2_report": ["b2-report"],
    "b2_po": ["b2-po-pre", "b2-po-post"], "b2_contract": ["b2-contract"],
    "d-w3": ["d-w3-pre", "d-w3-post"], "d-w5": ["d-w5-pre", "d-w5-post"],
    "d-w10": ["d-w10-pre", "d-w10-post"], "org-w12": ["org-w12-pre", "org-w12-post"],
    "contract-import": ["contract-import"],
}.items():
    rows = [row for name in names for row in read_rows(OUT / f"{name}.jsonl")]
    if rows:
        groups[group] = stats(rows)
        groups[group]["result_files"] = [f"{name}.jsonl" for name in names if (OUT / f"{name}.jsonl").exists()]
        routes = Counter()
        missing_raw = 0
        for name in names:
            for row in read_rows(OUT / f"{name}.jsonl"):
                file = f"{row['id']}-{row.get('repeat', 1)}.json"
                raw = OUT / f"{name}-raw" / file
                if not raw.exists():
                    raw = OUT / f"{name}-settled-raw" / file
                if not raw.exists():
                    missing_raw += 1
                    continue
                blob = json.loads(raw.read_text())
                traces = [blob.get("trace") or {}] + [record.get("trace") or {} for record in
                          (blob.get("children") or {}).values() if record.get("run_type") != "open"]
                seen = set()
                for trace in traces:
                    for event in trace.get("events") or []:
                        key = event.get("id") or ((trace.get("run") or {}).get("id"), event.get("sequence"), event.get("event_type"), event.get("created_at"))
                        if key in seen:
                            continue
                        seen.add(key)
                        if event["event_type"] in {"model.route_selected", "model.route_fallback"}:
                            routes[event["event_type"]] += 1
        groups[group]["route_events"] = dict(routes)
        groups[group]["missing_raw_samples"] = missing_raw
        wall = sum(stage.get("seconds", 0) for stage in domain_progress if stage["name"] in names)
        if wall:
            groups[group]["measurement_command_wall_seconds"] = round(wall, 3)
            groups[group]["completed_per_minute"] = round(groups[group]["completed"] / wall * 60, 3)
            groups[group]["offered_per_minute"] = round(len(rows) / wall * 60, 3)
        if group.startswith("d-w") or group == "org-w12":
            heavy_ids = {"rpt-01", "rpt-07", "plan-02"}
            for label, heavy in [("heavy", True), ("light", False)]:
                subset = [row for row in rows if (row["id"] in heavy_ids) == heavy]
                seconds = [row["seconds"] for row in subset if not row.get("error") and row.get("seconds") is not None]
                waits = [(row.get("ledger") or {}).get("queue_wait_seconds") for row in subset]
                waits = [value for value in waits if value is not None]
                accumulated = []
                for name in names:
                    for row in read_rows(OUT / f"{name}.jsonl"):
                        if (row["id"] in heavy_ids) != heavy:
                            continue
                        raw = OUT / f"{name}-raw" / f"{row['id']}-{row.get('repeat', 1)}.json"
                        if not raw.exists():
                            continue
                        events = (json.loads(raw.read_text()).get("trace") or {}).get("events") or []
                        enqueued = sorted(datetime.fromisoformat(event["created_at"].replace("Z", "+00:00")).timestamp()
                                          for event in events if event["event_type"] == "run.enqueued")
                        started = sorted(datetime.fromisoformat(event["created_at"].replace("Z", "+00:00")).timestamp()
                                         for event in events if event["event_type"] == "run.started")
                        if enqueued and started:
                            accumulated.append(sum(max(0, end - start) for start, end in zip(enqueued, started)))
                groups[group][label] = {"samples": len(seconds), "client_errors": sum(bool(row.get("error")) for row in subset),
                    "p50_seconds": pct(seconds, .5), "p95_seconds": pct(seconds, .95) if len(seconds) >= 20 else None,
                    "first_queue_p50_seconds": pct(waits, .5), "first_queue_p95_seconds": pct(waits, .95),
                    "legacy_queue_sum_p50_seconds": pct(accumulated, .5),
                    "legacy_queue_sum_p95_seconds": pct(accumulated, .95)}
            peaks = {}
            for sample in read_rows(OUT / f"{group}-gates.jsonl"):
                for key, value in sample["gates"].items():
                    peaks[key] = max(peaks.get(key, 0), value)
            groups[group]["gate_peaks"] = peaks
        final = [row for name in names for row in read_rows(OUT / f"{name}-final-ledgers.jsonl")]
        if final:
            ledgers = [row["ledger"] for row in final if row.get("ledger")]
            groups[group]["final_ledger_snapshot"] = {
                "runs": len(final), "ledgers": len(ledgers),
                "run_statuses": dict(Counter(ledger["run_status"] for ledger in ledgers)),
                "recorded_cost_cny": round(sum(ledger["cost_cny"] for ledger in ledgers), 6),
                "unknown_usage_calls": sum(ledger.get("unknown_usage_calls", 0) for ledger in ledgers)}
            if "heavy" in groups[group]:
                heavy_final = [row for row in final if row["id"] in {"rpt-01", "rpt-07", "plan-02"}]
                replied = {row.get("run_id") for row in rows if row["id"] in {"rpt-01", "rpt-07", "plan-02"} and not row.get("error")}
                groups[group]["heavy"]["final_root_statuses"] = dict(Counter(
                    row["ledger"]["run_status"] for row in heavy_final if row.get("ledger")))
                groups[group]["heavy"]["replied_root_statuses"] = dict(Counter(
                    row["ledger"]["run_status"] for row in heavy_final if row.get("ledger") and row.get("run_id") in replied))
        tree = {}
        for name in names:
            snapshot = OUT / f"{name}-settled.json"
            if snapshot.exists():
                tree.update({row["id"]: row for row in json.loads(snapshot.read_text())["rows"]})
        if tree:
            groups[group]["final_task_tree"] = {
                "runs": len(tree), "active": sum(row["status"] in {"queued", "running", "waiting_for_tasks"} for row in tree.values()),
                "statuses": dict(Counter(f"{row['run_type']}:{row['status']}" for row in tree.values())),
                "failure_codes": dict(Counter(f"{row['run_type']}:{(row.get('error_json') or {}).get('code', '未记录')}"
                                               for row in tree.values() if row["status"] == "failed"))}

baseline_golden = read_rows(EXPORTS / "after-all-golden.jsonl")
baselines = {"after_all_golden": stats(baseline_golden)} if baseline_golden else {}
for group, name in [("dev_final", "golden-hard-dev7-react"), ("heldout_final", "golden-heldout-final-react")]:
    rows = read_rows(EXPORTS / f"{name}.jsonl")
    if rows:
        baselines[group] = stats(rows)
        baselines[group]["source"] = f"{name}.jsonl"
        baselines[group]["scope_note"] = "记录23/C8的同一seed_v2集合。部分报告属于当时预算未放宽的流程，质量可按同一硬检查复核，完整报告成本/延迟不直接比较。"
for group, files in {"b2_text2sql": ["b2-t2s"], "b2_report": ["b2-report"],
                     "b2_po": ["b2-po1", "b2-po2"], "b2_contract": ["b2-contract"]}.items():
    rows = [row for name in files for row in read_rows(EXPORTS / f"{name}.jsonl")]
    if rows:
        baselines[group] = stats(rows)
        baselines[group]["sources"] = [f"{name}.jsonl" for name in files]
        if group == "b2_report":
            baselines[group]["scope_note"] = "记录24的月报预算不足，缺洞察/审阅；不作为完整月报性能与成本基线。"
for group, prefix in [("d-w3", "d-w3"), ("d-w5", "d-w5"), ("d-w10", "d-w10"),
                      ("org-w12", "c-org-w12"), ("latest-w5", "after-all-w5")]:
    rows = read_rows(EXPORTS / f"{prefix}-pre.jsonl") + read_rows(EXPORTS / f"{prefix}-post.jsonl")
    if rows:
        baselines[group] = stats(rows)
        heavy = [row for row in rows if row["id"] in {"rpt-01", "rpt-07", "plan-02"}]
        elapsed = [row["seconds"] for row in heavy if not row.get("error") and row.get("seconds") is not None]
        baselines[group]["heavy"] = {"samples": len(elapsed), "client_errors": sum(bool(row.get("error")) for row in heavy),
                                     "p50_seconds": pct(elapsed, .5)}

fault_files = {"test_llm", "test_provider_errors", "test_execution_contract", "test_submit",
               "test_unclaimed_dispatch", "test_execute_run_db_retry", "test_run_api", "test_retry_lease",
               "test_retry_accounting", "test_retry_after", "test_recovery_contract", "test_dead_letter_disposition",
               "test_breaker_concurrency", "test_finalize_all_paths", "test_run_lifecycle", "test_error_registry",
               "test_embedding_budget", "test_tool_execution"}
tree = ET.parse(EXPORTS / "regression-20261202/junit.xml")
fault_tests = [case for case in tree.getroot().iter("testcase") if case.attrib["classname"].split(".")[-1] in fault_files]
faults = {"source": "../regression-20261202/junit.xml", "mode": "实验室注入与真实 Postgres/Redis；不含 live 厂商 429 或杀 worker",
          "tests": len(fault_tests), "failed": sum(case.find("failure") is not None or case.find("error") is not None for case in fault_tests),
          "skipped": sum(case.find("skipped") is not None for case in fault_tests),
          "by_module": dict(Counter(case.attrib["classname"] for case in fault_tests))}
report = {"scope": "2026-12-02 完整实验当前快照", "loads": loads, "groups": groups, "baselines": baselines,
          "fault_injection": faults, "limitations": ["质量按现有评分器硬检查，主观 judge 项不计入通过数。",
              "所有人民币金额按仓库固定价表估算，不代表真实账单。", "客户端超时不算服务端结束；另存 scoped settle 快照。",
              "heldout 已在历史使用，本次是回归，不是新留出验证。", "样本少于 300 不报 P99；领域样本少于 20 不报 P95。"]}
manifest_path = OUT / "manifest.json"
if manifest_path.exists():
    manifest = json.loads(manifest_path.read_text())
    report["source_changes_during_experiment"] = manifest.get("source_changes_during_experiment")
live = read_rows(OUT / "live-history.jsonl")
if live:
    report["live_progress"] = live[-1]
review = OUT / "semantic-review.json"
if review.exists():
    report["semantic_review"] = json.loads(review.read_text())
wave_audit = OUT / "wave-resume-audit.json"
if wave_audit.exists():
    report["wave_resume_audit"] = json.loads(wave_audit.read_text())
complete_path = OUT / "postprocess-complete.json"
report["execution_complete"] = complete_path.exists() and json.loads(complete_path.read_text())["complete"]
runtime_path = OUT / "final-runtime.json"
if runtime_path.exists():
    report["final_runtime"] = json.loads(runtime_path.read_text())
(OUT / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n")
print(json.dumps({"load_stages": list(loads), "domain_groups": list(groups), "fault_tests": faults["tests"]}))
