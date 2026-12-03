"""按压测会话补采后台标题和最终费用，原始客户端结果保持不变。"""

import argparse
import asyncio
import importlib.util
import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from backend.db import Database


parser = argparse.ArgumentParser()
parser.add_argument("--input", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--wait", type=float, default=180)
args = parser.parse_args()
root = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location("load_runner", root / "scripts/load_test_chat.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
data = json.loads(Path(args.input).read_text())
db = Database()
snapshot = asyncio.run(runner._settle_runs(db, data["results"], timeout_seconds=args.wait, interval_seconds=2))
by_type = defaultdict(Counter)
errors = Counter()
for row in snapshot["runs"]:
    by_type[row["run_type"]][row["status"]] += 1
    if row.get("error_code"):
        errors[(row["run_type"], row["error_code"])] += 1
sessions = [row["session_id"] for row in data["results"]]
output = {"captured_at": datetime.now(timezone.utc).isoformat(), "follow_up": snapshot,
          "by_run_type": dict(by_type), "errors": [{"run_type": kind, "code": code, "count": count}
                                                    for (kind, code), count in errors.items()],
          "usage": runner._ledger_usage(sessions, requests=len(sessions), db=db),
          "routes": db.session_route_counts(sessions)}
Path(args.out).write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str))
db.engine.dispose()
print(json.dumps({"by_run_type": dict(by_type), "errors": output["errors"],
                  "unfinished": snapshot["unfinished_count"]}, ensure_ascii=False))
