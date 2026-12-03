"""只读追溯两轮领域死信到原题与主对话，区分任务数量和用户请求数量。"""

import json
from collections import Counter, defaultdict
from pathlib import Path

from sqlalchemy import bindparam, create_engine, text

from backend.config import env


OUT = Path(__file__).resolve().parent
audit = json.loads((OUT / "dead-letter-audit.json").read_text())
dead = {row["run_id"]: dict(row) for row in audit["rows"]
        if row["batch"].startswith(("首次领域轮次/", "正式重跑/"))}
roots = {}
for directory, phase in [(OUT, "正式重跑"), (OUT.parent / "full-20261202", "首次领域轮次")]:
    stages = json.loads((directory / "domain-progress.json").read_text())
    for stage in stages:
        if not stage.get("runs"):
            continue
        path = directory / f"{stage['name']}.jsonl"
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if row.get("run_id"):
                roots.setdefault(row["run_id"], {"phase": phase, "root_batch": stage["name"],
                    "case_id": row["id"], "repeat": row.get("repeat"),
                    "answer": row.get("answer"), "client_error": row.get("error")})

engine = create_engine(env("KA_ACCOUNT_DB_URL"))
with engine.connect() as connection:
    connection.execute(text("SET TRANSACTION READ ONLY"))
    parents = [dict(row) for row in connection.execute(text("""
      WITH RECURSIVE chain AS (
        SELECT r.id origin,r.id,r.owner_run_id,r.parent_run_id,r.status,0 depth,ARRAY[CAST(r.id AS text)] seen
        FROM agent_runs r WHERE r.id IN :ids
        UNION ALL
        SELECT c.origin,r.id,r.owner_run_id,r.parent_run_id,r.status,c.depth+1,c.seen || CAST(r.id AS text)
        FROM chain c JOIN agent_runs r ON r.id=c.owner_run_id OR r.id=c.parent_run_id
        WHERE c.depth<32 AND NOT r.id=ANY(c.seen)
      ) SELECT origin,id,status,depth FROM chain ORDER BY depth
    """).bindparams(bindparam("ids", expanding=True)), {"ids": list(dead)}).mappings()]
    for row in parents:
        if row["id"] in roots and "root_id" not in dead[row["origin"]]:
            dead[row["origin"]].update(root_id=row["id"],root_status=row["status"],**roots[row["id"]])
    events = [dict(row) for row in connection.execute(text("""
      SELECT run_id,event_type,created_at,payload_json FROM run_events
      WHERE run_id IN :ids AND event_type LIKE 'run.%' ORDER BY created_at,sequence
    """).bindparams(bindparam("ids", expanding=True)), {"ids": list(dead)}).mappings()]
    counts = [dict(row) for row in connection.execute(text("""
      SELECT r.id,
        (SELECT count(*) FROM model_calls m WHERE m.run_id=r.id) model_calls,
        (SELECT count(*) FROM agent_steps s WHERE s.run_id=r.id) steps,
        (SELECT count(*) FROM tool_calls t WHERE t.run_id=r.id) tool_calls
      FROM agent_runs r WHERE r.id IN :ids
    """).bindparams(bindparam("ids", expanding=True)), {"ids": list(dead)}).mappings()]
for row in counts:
    dead[row["id"]].update({key: value for key,value in row.items() if key!="id"})
by_run = defaultdict(list)
for event in events:
    by_run[event["run_id"]].append(event)
for run_id, row in dead.items():
    own = by_run[run_id]
    row["capacity_parks"] = sum(e["event_type"]=="run.retry_scheduled" and e["payload_json"].get("kind")=="capacity" for e in own)
    row["sweeper_republishes"] = sum(e["event_type"]=="run.requeued_by_sweeper" for e in own)
    row["worker_claims"] = sum(e["event_type"]=="run.started" and e["payload_json"].get("actor_type")=="worker" for e in own)
    row["events"] = own
phases = {}
for phase in ["首次领域轮次", "正式重跑"]:
    rows = [r for r in dead.values() if r["batch"].startswith(phase+"/")]
    root_rows = {r["root_id"]:r for r in rows}
    capacity = [r for r in rows if r["code"]=="CAPACITY_TIMEOUT"]
    groups = Counter((r["case_id"],r["code"]) for r in rows)
    phases[phase] = {"dead_letters":len(rows),"by_code":dict(Counter(r["code"] for r in rows)),
      "affected_chat_requests":len(root_rows),"final_root_statuses":dict(Counter(r["root_status"] for r in root_rows.values())),
      "capacity_no_steps":sum(r["steps"]==0 for r in capacity),
      "capacity_no_worker_claim":sum(r["worker_claims"]==0 for r in capacity),
      "capacity_with_parks":sum(r["capacity_parks"]>0 for r in capacity),
      "capacity_with_sweeper_republish":sum(r["sweeper_republishes"]>0 for r in capacity),
      "by_case":[{"case_id":case,"code":code,"count":count} for (case,code),count in groups.most_common()]}
result={"phases":phases,"rows":list(dead.values())}
engine.dispose()
(OUT / "dead-letter-domain-details.json").write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str)+"\n")
print(json.dumps(phases,ensure_ascii=False,indent=2))
