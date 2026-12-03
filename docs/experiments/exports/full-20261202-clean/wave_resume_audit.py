"""核对正式原始轨迹中的父任务恢复间隙，避免把重投等待归为模型耗时。"""

import json
import math
from collections import defaultdict
from datetime import datetime
from pathlib import Path


OUT = Path(__file__).resolve().parent
groups = defaultdict(list)
seen = set()
for folder in sorted(OUT.glob("*-raw")):
    for path in sorted(folder.glob("*.json")):
        blob = json.loads(path.read_text())
        trace = blob.get("trace") or {}
        run_id = (trace.get("run") or {}).get("id")
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        events = trace.get("events") or []
        for index, event in enumerate(events):
            if event["event_type"] != "run.resumed":
                continue
            following = events[index + 1:]
            started = next((row for row in following if row["event_type"] == "run.started"), None)
            if not started:
                continue
            end = datetime.fromisoformat(started["created_at"].replace("Z", "+00:00"))
            begin = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
            between = [row for row in following if row["sequence"] < started["sequence"]]
            groups[folder.name.removesuffix("-raw").removesuffix("-settled")].append({
                "sample": path.name, "run_id": run_id,
                "seconds": round((end - begin).total_seconds(), 6),
                "resumed_at": event["created_at"], "started_at": started["created_at"],
                "sweeper_events": [row for row in between if row["event_type"] == "run.requeued_by_sweeper"],
                "outbox_history": [{key: row.get(key) for key in ["id", "status", "created_at", "dispatch_at", "next_attempt_at"]}
                                   for row in trace.get("outbox", [])],
            })
result = {}
for name, rows in groups.items():
    seconds = sorted(row["seconds"] for row in rows)
    result[name] = {"resume_count": len(rows), "p50_seconds": seconds[math.ceil(len(rows) * .5) - 1],
                    "max_seconds": seconds[-1], "over_10_seconds": sum(value > 10 for value in seconds),
                    "sweeper_repaired": sum(bool(row["sweeper_events"]) for row in rows),
                    "slow_samples": [row for row in rows if row["seconds"] > 10]}
(OUT / "wave-resume-audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
print(json.dumps({"groups": len(result), "slow_resume_count": sum(row["over_10_seconds"] for row in result.values())}))
