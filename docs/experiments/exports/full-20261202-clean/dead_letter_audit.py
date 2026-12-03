"""只读核对死信，并按已保存的实验根任务归属批次；不重放或修改任何死信。"""

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from sqlalchemy import create_engine, text

from backend.config import env


OUT = Path(__file__).resolve().parent
EXPORTS = OUT.parent
labels = {}
for directory, origin in [(OUT, "正式重跑"), (EXPORTS / "full-20261202", "首次领域轮次")]:
    progress = json.loads((directory / "domain-progress.json").read_text())
    measurements = {row["name"] for row in progress if row.get("runs")}
    measurements.add("contract-import")
    for name in sorted(measurements):
        path = directory / f"{name}.jsonl"
        if path.exists():
            for line in path.read_text().splitlines():
                row = json.loads(line)
                if row.get("run_id"):
                    labels.setdefault(row["run_id"], f"{origin}/{name}")
    for path in sorted(directory.glob("*.json")):
        blob = json.loads(path.read_text())
        if not isinstance(blob, dict) or not isinstance(blob.get("results"), list):
            continue
        for row in blob["results"]:
            if isinstance(row, dict) and row.get("run_id"):
                labels.setdefault(row["run_id"], f"负载或诊断/{path.stem}")
    for path in directory.glob("golden-core-pre-pilot-raw/*.json"):
        blob = json.loads(path.read_text())
        run_id = (blob.get("trace", {}).get("run") or {}).get("id")
        if run_id:
            labels.setdefault(run_id, "首次领域试跑/pilot")

engine = create_engine(env("KA_ACCOUNT_DB_URL"))
with engine.connect() as connection:
    connection.execute(text("SET TRANSACTION READ ONLY"))
    rows = [dict(row) for row in connection.execute(text("""
        SELECT d.id dead_letter_id,d.original_job_id run_id,d.job_type,d.attempts,
          d.error_json->>'code' code,d.error_json->>'message' message,
          d.created_at dead_letter_created_at,d.disposition,
          r.run_type,r.org_id,r.user_id,r.status run_status,
          r.created_at run_created_at,r.started_at,r.ended_at,r.deadline_at,
          r.parent_run_id,r.owner_run_id,r.input_json->>'session_id' session_id,
          extract(epoch FROM r.started_at-r.created_at) queue_seconds,
          extract(epoch FROM r.deadline_at-r.created_at) deadline_seconds,
          extract(epoch FROM r.ended_at-r.started_at) execution_seconds
        FROM dead_letter_jobs d LEFT JOIN agent_runs r ON r.id=d.original_job_id
        ORDER BY d.created_at,d.id
    """)).mappings()]
    ancestors = [dict(row) for row in connection.execute(text("""
        WITH RECURSIVE parents AS (
          SELECT d.id dead_letter_id,r.id ancestor_id,r.owner_run_id,r.parent_run_id,0 depth,
            ARRAY[CAST(r.id AS text)] seen
          FROM dead_letter_jobs d JOIN agent_runs r ON r.id=d.original_job_id
          UNION ALL
          SELECT a.dead_letter_id,r.id,r.owner_run_id,r.parent_run_id,a.depth+1,a.seen || CAST(r.id AS text)
          FROM parents a JOIN agent_runs r ON r.id=a.owner_run_id OR r.id=a.parent_run_id
          WHERE a.depth < 32 AND NOT r.id=ANY(a.seen)
        ) SELECT dead_letter_id,ancestor_id,depth FROM parents ORDER BY depth
    """)).mappings()]

attributed = {}
for row in ancestors:
    if row["ancestor_id"] in labels:
        attributed.setdefault(row["dead_letter_id"], labels[row["ancestor_id"]])
manifest = json.loads((OUT / "manifest.json").read_text())
begin = datetime.fromisoformat(manifest["started_at_utc"])
end = datetime.fromisoformat(manifest["finished_at_utc"])
for row in rows:
    row["batch"] = attributed.get(row["dead_letter_id"], "未匹配实验根任务")
    row["in_experiment_time_window"] = begin <= row["dead_letter_created_at"] <= end


def grouped(source, keys):
    counts = Counter(tuple(row.get(key) for key in keys) for row in source)
    return [dict(zip(keys, key), count=count) for key, count in counts.most_common()]


matched = [row for row in rows if row["dead_letter_id"] in attributed]
groups = defaultdict(list)
for row in matched:
    groups[(row["batch"], row["run_type"], row["code"])].append(row)
latencies = []
for (batch, kind, code), group in groups.items():
    queues = sorted(float(row["queue_seconds"]) for row in group if row["queue_seconds"] is not None)
    budgets = sorted({float(row["deadline_seconds"]) for row in group if row["deadline_seconds"] is not None})
    latencies.append({"batch": batch, "run_type": kind, "code": code, "count": len(group),
                      "queue_p50_seconds": median(queues) if queues else None,
                      "budget_seconds": budgets, "never_started": sum(row["started_at"] is None for row in group)})
result = {
    "captured_at_utc": datetime.now(timezone.utc).isoformat(),
    "experiment_time_window": [begin.isoformat(), end.isoformat()],
    "database_total": len(rows), "matched_experiment_dead_letters": len(matched),
    "unmatched_dead_letters": len(rows)-len(matched),
    "by_type_and_code": grouped(rows, ["run_type", "code"]),
    "by_org_type_code": grouped(rows, ["org_id", "run_type", "code"]),
    "by_disposition": grouped(rows, ["disposition"]),
    "by_batch_type_code": grouped(matched, ["batch", "run_type", "code"]),
    "by_phase": dict(Counter(row["batch"].split("/")[0] for row in matched)),
    "unmatched_by_window": grouped([row for row in rows if row["dead_letter_id"] not in attributed],
                                   ["in_experiment_time_window", "run_type", "code"]),
    "batch_latencies": latencies,
    "rows": rows,
}
engine.dispose()
(OUT / "dead-letter-audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str) + "\n")
print(json.dumps({key: result[key] for key in ["database_total", "matched_experiment_dead_letters",
    "unmatched_dead_letters", "by_type_and_code", "by_org_type_code", "by_disposition", "unmatched_by_window"]},
    ensure_ascii=False, default=str))
