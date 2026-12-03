"""按实验任务树汇总模型失败与降级；只读，不修改熔断或任务。"""

import argparse
import json
from pathlib import Path

from sqlalchemy import bindparam, create_engine, text

from backend.config import env


parser = argparse.ArgumentParser()
parser.add_argument("--snapshot", required=True)
parser.add_argument("--out", required=True)
args = parser.parse_args()
snapshot = json.loads(Path(args.snapshot).read_text())
rows = snapshot.get("rows", snapshot.get("follow_up", {}).get("runs", []))
ids = [row.get("id", row.get("run_id")) for row in rows]
engine = create_engine(env("KA_ACCOUNT_DB_URL"))
with engine.connect() as connection:
    def query(sql):
        return [dict(row) for row in connection.execute(text(sql).bindparams(bindparam("ids", expanding=True)),
                                                        {"ids": ids}).mappings()]

    output = {
        "failed_calls": query("""
          SELECT provider,status,error_json->>'code' code,error_json->>'kind' kind,
                 error_json->>'exc_type' exc_type,error_json->>'message' message,count(*) n
          FROM model_calls WHERE run_id IN :ids AND status!='succeeded' GROUP BY 1,2,3,4,5,6
        """),
        "fallback_reasons": query("""
          SELECT payload_json->>'reason' reason,payload_json->>'reason_detail' detail,count(*) n
          FROM run_events WHERE run_id IN :ids AND event_type='model.route_fallback' GROUP BY 1,2
        """),
        "failure_samples": query("""
          SELECT provider,error_json FROM model_calls WHERE run_id IN :ids AND status!='succeeded' LIMIT 3
        """),
    }
engine.dispose()
Path(args.out).write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str))
print(json.dumps({key: value for key, value in output.items() if key != "failure_samples"}, ensure_ascii=False))
