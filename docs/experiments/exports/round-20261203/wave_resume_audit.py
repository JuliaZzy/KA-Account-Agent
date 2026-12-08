"""核对这一轮原始轨迹里的父任务恢复间隙。"""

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
            if event.get("event_type") != "run.resumed":
                continue
            following = events[index + 1:]
            started = next((row for row in following if row.get("event_type") == "run.started"), None)
            if not started:
                continue
            end = datetime.fromisoformat(started["created_at"].replace("Z", "+00:00"))
            begin = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
            between = [row for row in following if row.get("sequence", 0) < started.get("sequence", 0)]
            groups[folder.name.removesuffix("-raw")].append({
                "sample": path.name,
                "run_id": run_id,
                "seconds": round((end - begin).total_seconds(), 6),
                "sweeper_events": [row for row in between if row.get("event_type") == "run.requeued_by_sweeper"],
            })
result = {}
for name, rows in groups.items():
    seconds = sorted(row["seconds"] for row in rows)
    slow = [row for row in rows if row["seconds"] > 10]
    result[name] = {
        "resume_count": len(rows),
        "p50_seconds": seconds[math.ceil(len(seconds) * 0.5) - 1],
        "max_seconds": seconds[-1],
        "over_10_seconds": len(slow),
        "over_10_with_sweeper": sum(bool(row["sweeper_events"]) for row in slow),
    }
(OUT / "wave-resume-audit.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
print(json.dumps(result, ensure_ascii=False))
