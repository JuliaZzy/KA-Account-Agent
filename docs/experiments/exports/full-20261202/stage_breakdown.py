"""按准确会话范围拆分排队、执行和模型耗时，不把后台失败当成聊天失败。"""

import argparse
import json
from pathlib import Path

from sqlalchemy import bindparam, create_engine, text

from backend.config import env


parser = argparse.ArgumentParser()
parser.add_argument("--input", required=True)
parser.add_argument("--out", required=True)
args = parser.parse_args()
data = json.loads(Path(args.input).read_text())
sessions = [row["session_id"] for row in data["results"]]
engine = create_engine(env("KA_ACCOUNT_DB_URL"))
prefix = """
WITH RECURSIVE scoped AS (
  SELECT id FROM agent_runs WHERE run_type='chat' AND input_json->>'session_id' IN :sessions
  UNION
  SELECT child.id FROM agent_runs child JOIN scoped parent
    ON child.owner_run_id=parent.id OR child.parent_run_id=parent.id
)
"""
with engine.connect() as connection:
    def query(sql):
        return [dict(row) for row in connection.execute(
            text(prefix + sql).bindparams(bindparam("sessions", expanding=True)), {"sessions": sessions}).mappings()]

    output = {"session_count": len(sessions), "units": "seconds", "runs": query("""
      SELECT r.run_type,r.status,count(*) n,
        percentile_cont(.5) WITHIN GROUP (ORDER BY extract(epoch FROM r.started_at-r.created_at)) first_queue_p50,
        percentile_cont(.95) WITHIN GROUP (ORDER BY extract(epoch FROM r.started_at-r.created_at)) first_queue_p95,
        percentile_cont(.5) WITHIN GROUP (ORDER BY extract(epoch FROM r.ended_at-r.started_at)) execution_wall_p50,
        percentile_cont(.95) WITHIN GROUP (ORDER BY extract(epoch FROM r.ended_at-r.started_at)) execution_wall_p95
      FROM agent_runs r JOIN scoped s ON s.id=r.id GROUP BY 1,2
    """), "models": query("""
      SELECT r.run_type,m.provider,m.model,m.status,
        coalesce(m.request_json->>'purpose',step.input_json->>'purpose','未记录') purpose,count(*) n,
        percentile_cont(.5) WITHIN GROUP (ORDER BY m.latency_ms/1000.0) latency_p50,
        percentile_cont(.95) WITHIN GROUP (ORDER BY m.latency_ms/1000.0) latency_p95,
        sum(m.prompt_tokens) prompt_tokens,sum(m.completion_tokens) completion_tokens
      FROM model_calls m JOIN agent_runs r ON r.id=m.run_id JOIN scoped s ON s.id=r.id
        LEFT JOIN agent_steps step ON step.id=m.step_id GROUP BY 1,2,3,4,5
    """), "event_balance": query("""
      , balances AS (
        SELECT r.id,r.run_type,r.status,
          count(*) FILTER (WHERE e.event_type='model.started') started,
          count(*) FILTER (WHERE e.event_type='model.completed') completed,
          count(*) FILTER (WHERE e.event_type='model.failed') failed
        FROM agent_runs r JOIN scoped s ON s.id=r.id LEFT JOIN run_events e ON e.run_id=r.id
        GROUP BY r.id,r.run_type,r.status
      )
      SELECT run_type,status,sum(started) started_events,sum(completed) completed_events,
        sum(failed) failed_events,sum(greatest(started-completed-failed,0)) unclosed_started_events
      FROM balances GROUP BY 1,2
    """), "title_effects": query("""
      SELECT r.status,(r.input_json ? 'provisional_title') has_provisional_label,
        (session.title IS NOT DISTINCT FROM r.input_json->>'provisional_title') same_as_provisional,count(*) n
      FROM agent_runs r JOIN scoped scope ON scope.id=r.id
        JOIN sessions session ON session.id=r.input_json->>'session_id'
      WHERE r.run_type='open' GROUP BY 1,2,3
    """)}
engine.dispose()
Path(args.out).write_text(json.dumps(output, ensure_ascii=False, indent=2, default=str))
print(json.dumps({"sessions": len(sessions), "run_groups": len(output["runs"]), "model_groups": len(output["models"])}))
