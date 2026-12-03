"""只读记录当前负载批次的临时进度；正式数字仍按会话清单汇总。"""

import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text

from backend.config import env


out = Path(__file__).resolve().parent
stages = json.loads((out / "load-progress.json").read_text())
stage = stages[-1]
engine = create_engine(env("KA_ACCOUNT_DB_URL"))
with engine.connect() as connection:
    parameters = {"start": stage["started_at"]}
    rows = [dict(row) for row in connection.execute(text("""
        SELECT run_type,status,count(*) n FROM agent_runs WHERE created_at>=:start GROUP BY run_type,status
    """), parameters).mappings()]
    failures = connection.execute(text("""
        SELECT count(*) FROM model_calls WHERE created_at>=:start AND status!='succeeded'
    """), parameters).scalar()
    fallbacks = connection.execute(text("""
        SELECT count(*) FROM run_events WHERE created_at>=:start AND event_type='model.route_fallback'
    """), parameters).scalar()
record = {"at": datetime.now(timezone.utc).isoformat(), "stage": stage["name"],
          "scope": "临时时间窗，最终以实验会话归属为准", "counts": rows,
          "failed_model_calls": failures, "fallbacks": fallbacks}
engine.dispose()
with (out / "live-history.jsonl").open("a") as stream:
    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
print(json.dumps(record, ensure_ascii=False))
