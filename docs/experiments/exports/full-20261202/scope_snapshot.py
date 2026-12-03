"""只追踪本批实验的任务树，避免把客户端超时误当作服务端结束。"""

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import bindparam, create_engine, text

from backend.config import env


parser = argparse.ArgumentParser()
parser.add_argument("--input", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--wait", type=float, default=0)
args = parser.parse_args()
source = Path(args.input)
if source.suffix == ".jsonl":
    results = [json.loads(line) for line in source.read_text().splitlines()]
else:
    results = json.loads(source.read_text())["results"]
ids = [row["run_id"] for row in results if row.get("run_id")]
engine = create_engine(env("KA_ACCOUNT_DB_URL"))
query = text("""
WITH RECURSIVE scoped AS (
    SELECT id FROM agent_runs WHERE id IN :ids
    UNION
    SELECT child.id FROM agent_runs child JOIN scoped parent
      ON child.owner_run_id=parent.id OR child.parent_run_id=parent.id
)
SELECT r.id,r.run_type,r.status,r.attempts,r.error_json,r.created_at,r.ended_at,r.deadline_at
FROM agent_runs r JOIN scoped s ON r.id=s.id ORDER BY r.created_at
""").bindparams(bindparam("ids", expanding=True))
deadline = time.monotonic() + args.wait
while True:
    with engine.connect() as connection:
        rows = [dict(row) for row in connection.execute(query, {"ids": ids}).mappings()] if ids else []
    active = [row for row in rows if row["status"] in {"queued", "running", "waiting_for_tasks"}]
    snapshot = {"captured_at": datetime.now(timezone.utc).isoformat(), "roots": ids,
                "active": len(active), "waiting_for_user": sum(row["status"] == "waiting_for_user" for row in rows),
                "rows": rows}
    Path(args.out).write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, default=str) + "\n")
    if not active or time.monotonic() >= deadline:
        print(json.dumps({"roots": len(ids), "runs": len(rows), "active": len(active)}), flush=True)
        break
    time.sleep(2)
engine.dispose()
raise SystemExit(1 if active else 0)
