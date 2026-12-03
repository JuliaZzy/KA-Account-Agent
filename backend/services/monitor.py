"""The monitor reads the ledger. It does not keep a second metrics store.

`/metrics` is one distributor's Prometheus text, for the signed-in user.
`/metrics/scrape` is the same families for every distributor, which Prometheus
pulls. Queue depth and the SSE gauge are process-wide, so they are not labeled
by distributor. `/monitor` is the signed-in snapshot plus the SLO checks.
"""

from __future__ import annotations

from typing import Any

from redis import Redis

from ..config import celery_broker_url
from ..db import Database
from ..redis_store import client
from .entry_guard import limits, mcp_tools_enabled, queue_enabled, send_email_enabled

_SSE_KEY = "pd:sse:open"
_QUEUE = "ka_account"

_RECOVERY_METRICS = {
    "agent_infrastructure_attempts_total": "infrastructure",
    "agent_business_failures_total": "business",
    "agent_content_repairs_total": "content",
    "agent_embedding_attempts_total": "embedding",
    "agent_worker_loss_redeliveries_total": "worker_loss",
    "agent_dead_letters_pending": "dead_letters_pending",
}

_METRIC_HELP = (
    ("agent_run_created_total", "counter", "Runs stored for this org"),
    ("agent_run_completed_total", "counter", "Runs that reached succeeded"),
    ("agent_run_failed_total", "counter", "Runs that reached failed"),
    ("agent_run_duration_seconds", "histogram", "Seconds from start to end"),
    ("agent_queue_pending_jobs", "gauge", "execute_run messages still in Redis"),
    ("agent_queue_lag_seconds", "histogram", "Seconds from create until the run starts"),
    ("agent_worker_active_runs", "gauge", "Running runs whose lease has not expired"),
    ("agent_model_call_latency_seconds", "histogram", "Model call latency"),
    ("agent_model_error_total", "counter", "Model calls stored as failed"),
    ("agent_model_internal_error_total", "counter", "Model calls that failed inside our code"),
    ("agent_plan_truncated_total", "counter", "Planner outputs cut off by the model length limit"),
    ("agent_model_route_selected_total", "counter", "Times a route picked its primary model"),
    ("agent_model_route_fallback_total", "counter", "Times a route left the primary model"),
    ("agent_tool_call_total", "counter", "Tool calls stored for this org"),
    ("agent_tool_error_total", "counter", "Tool calls that failed or lost the response"),
    ("agent_side_effect_duplicate_prevented_total", "counter", "Side effects blocked by an idempotency key"),
    ("agent_sse_connection_count", "gauge", "Open run event streams"),
    ("agent_stuck_runs", "gauge", "Queued over 10 minutes, or running with an expired lease"),
    ("agent_oldest_queued_age_seconds", "gauge", "Age of the longest-waiting queued run, 0 when none"),
    ("agent_estimated_cost_cents_total", "counter", "Stored cost in cents, including estimated usage"),
)

_METRIC_HELP += tuple(
    (name, "gauge" if key == "dead_letters_pending" else "counter", f"Recovery ledger: {key}")
    for name, key in _RECOVERY_METRICS.items()
)

RUNBOOKS: tuple[dict[str, str], ...] = (
    {
        "id": "queue",
        "title": "排队变长",
        "body": (
            "看 Redis 里还没取走的 execute_run、正在跑的 run，以及 worker 日志。"
            "worker 不够就加大并发。下游已经超时或返回 429 时，先把该工具或该模型的并发降下来。"
            "这时候再加 worker，只会把下游打得更满。"
        ),
    },
    {
        "id": "stuck",
        "title": "卡住的 run 变多",
        "body": (
            "看 lease_expires_at、最后一条 run_events、最后一份 checkpoint，然后跑 sweeper。"
            "租约还没过期的慢任务（report.draft、po.draft）不要收掉。"
        ),
    },
    {
        "id": "side_effect",
        "title": "发信或 MCP 报错变多",
        "body": (
            "看 tool_calls.error_json。确认下游异常后，关上对应的环境变量开关。"
            "之后的调用进入 waiting_for_user，不自动重发。"
        ),
    },
    {
        "id": "model",
        "title": "模型 429 变多",
        "body": (
            "降低该 provider 的并发，晚一点再试，并告诉正在用的人可能会慢。"
            "没有第二家已经接好的备用模型，就不切换模型。"
        ),
    },
    {
        "id": "migration",
        "title": "迁移失败",
        "body": (
            "停止继续发布。看 Alembic 是否写到一半，用准备好的回滚把 schema 退回去。"
            "API 和 worker 必须对着同一版 schema。一边新一边旧会读到不存在的列。"
        ),
    },
)


def note_sse(opened: bool) -> None:
    """Count one open event stream. A Redis miss leaves the gauge unchanged."""
    try:
        if opened:
            client().incr(_SSE_KEY)
            return
        count = int(client().decr(_SSE_KEY))
        if count < 0:
            client().set(_SSE_KEY, 0)
    except Exception:
        return


def snapshot(db: Database, org_id: str) -> dict[str, Any]:
    """Ledger facts plus the two Redis gauges."""
    facts = db.monitor_facts(org_id)
    facts["recovery"] = db.recovery_facts(org_id)
    facts["pending_jobs"] = _pending_jobs()
    facts["sse_connections"] = _sse_connections()
    return facts


def metrics_text(db: Database, org_id: str) -> str:
    facts = snapshot(db, org_id)
    lines: list[str] = []
    values = _series(facts)
    for name, kind, help_text in _METRIC_HELP:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        if kind == "histogram":
            lines.extend(_histogram_lines(name, values[name]))
        else:
            lines.append(f"{name} {_num(values[name])}")
    return "\n".join(lines) + "\n"


def scrape_text(db: Database) -> str:
    """Prometheus text for every distributor. Each scrape recounts the ledger.

    Queue depth and the open event streams are one Redis list and one process
    counter. They are not repeated per distributor, or a sum across orgs would
    count the same jobs many times.
    """
    org_facts = []
    for org_id in db.distributor_ids():
        facts = db.monitor_facts(org_id)
        facts["recovery"] = db.recovery_facts(org_id)
        facts["pending_jobs"] = 0
        facts["sse_connections"] = 0
        org_facts.append((org_id, facts))
    lines: list[str] = []
    for name, kind, help_text in _METRIC_HELP:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        if name == "agent_queue_pending_jobs":
            lines.append(f"{name} {_num(_pending_jobs())}")
            continue
        if name == "agent_sse_connection_count":
            lines.append(f"{name} {_num(_sse_connections())}")
            continue
        for org_id, facts in org_facts:
            labels = _org_labels(org_id)
            value = _series(facts)[name]
            if kind == "histogram":
                lines.extend(_histogram_lines(name, value, labels))
            else:
                lines.append(f"{name}{labels} {_num(value)}")
    return "\n".join(lines) + "\n"


def monitor(db: Database, org_id: str) -> dict[str, Any]:
    facts = snapshot(db, org_id)
    cap = limits()
    return {
        "switches": {
            "send_email": send_email_enabled(),
            "mcp": mcp_tools_enabled(),
            "queue": queue_enabled(),
        },
        "slo": _slo(facts, cap.daily_tokens, cap.daily_cost_cents),
        "alerts": _alerts(facts, cap.daily_tokens, cap.daily_cost_cents),
        "runbooks": [dict(item) for item in RUNBOOKS],
        "charts": _charts(db, org_id, facts),
        "metrics": {
            "recovery": facts["recovery"],
            "created": facts["created"],
            "succeeded": facts["succeeded"],
            "failed": facts["failed"],
            "duration_p50": facts["duration"]["p50"],
            "duration_p95": facts["duration"]["p95"],
            "duration_p99": facts["duration"]["p99"],
            "queue_lag_p50": facts["queue_lag"]["p50"],
            "queue_lag_p95": facts["queue_lag"]["p95"],
            "queue_lag_p99": facts["queue_lag"]["p99"],
            "model_latency_p50": facts["model_latency"]["p50"],
            "model_latency_p95": facts["model_latency"]["p95"],
            "model_latency_p99": facts["model_latency"]["p99"],
            "tool_latency_p50": facts["tool_latency"]["p50"],
            "tool_latency_p95": facts["tool_latency"]["p95"],
            "tool_latency_p99": facts["tool_latency"]["p99"],
            "stages": facts["stages"],
            "plan": facts["plan"],
            "pending_jobs": facts["pending_jobs"],
            "active_runs": facts["active_runs"],
            "sse_connections": facts["sse_connections"],
            "stuck_runs": facts["stuck_runs"],
            "oldest_queued_seconds": facts["oldest_queued_seconds"],
            "model_errors": facts["model_errors"],
            "model_internal": facts["model_internal"],
            "model_internal_recent": facts["model_internal_recent"],
            "route_selected": facts["route_selected"],
            "route_fallback": facts["route_fallback"],
            "route_selected_recent": facts["route_selected_recent"],
            "route_fallback_recent": facts["route_fallback_recent"],
            "route_quality_gate_failed": facts["route_quality_gate_failed"],
            "plan_truncated": facts["plan_truncated"],
            "plan_truncated_recent": facts["plan_truncated_recent"],
            "tool_calls": facts["tool_calls"],
            "tool_errors": facts["tool_errors"],
            "duplicates": facts["duplicates"],
            "cost_cents": facts["cost_cents"],
            "daily_cost_cents": facts["daily_cost_cents"],
            "daily_tokens": facts["daily_tokens"],
            "daily_unknown_usage_calls": facts["daily_unknown_usage_calls"],
        },
    }


def _charts(db: Database, org_id: str, facts: dict[str, Any]) -> dict[str, Any]:
    window = db.monitor_charts(org_id)
    cap = limits()
    return {
        "hours": window["hours"],
        "duration": window["duration"],
        "duration_p50": window["duration_p50"],
        "duration_p95": window["duration_p95"],
        "duration_p99": window["duration_p99"],
        "queue": window["queue"],
        "queue_p50": window["queue_p50"],
        "queue_p95": window["queue_p95"],
        "queue_p99": window["queue_p99"],
        "levels": [
            {"label": "卡住", "value": facts["stuck_runs"], "limit": 10},
            {"label": "正在跑", "value": facts["active_runs"], "limit": cap.org_running or None},
            {"label": "待领", "value": facts["pending_jobs"], "limit": None},
        ],
    }


def _series(facts: dict[str, Any]) -> dict[str, Any]:
    return {
        **{name: facts.get("recovery", {}).get(key, 0) for name, key in _RECOVERY_METRICS.items()},
        "agent_run_created_total": facts["created"],
        "agent_run_completed_total": facts["succeeded"],
        "agent_run_failed_total": facts["failed"],
        "agent_run_duration_seconds": facts["duration"],
        "agent_queue_pending_jobs": facts["pending_jobs"],
        "agent_queue_lag_seconds": facts["queue_lag"],
        "agent_worker_active_runs": facts["active_runs"],
        "agent_model_call_latency_seconds": facts["model_latency"],
        "agent_model_error_total": facts["model_errors"],
        "agent_model_internal_error_total": facts["model_internal"],
        "agent_plan_truncated_total": facts["plan_truncated"],
        "agent_model_route_selected_total": facts["route_selected"],
        "agent_model_route_fallback_total": facts["route_fallback"],
        "agent_tool_call_total": facts["tool_calls"],
        "agent_tool_error_total": facts["tool_errors"],
        "agent_side_effect_duplicate_prevented_total": facts["duplicates"],
        "agent_sse_connection_count": facts["sse_connections"],
        "agent_stuck_runs": facts["stuck_runs"],
        "agent_oldest_queued_age_seconds": facts["oldest_queued_seconds"],
        "agent_estimated_cost_cents_total": facts["cost_cents"],
    }


def _org_labels(org_id: str) -> str:
    escaped = org_id.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')
    return f'{{org_id="{escaped}"}}'


def _bucket_labels(labels: str, edge: str) -> str:
    if not labels:
        return f'{{le="{edge}"}}'
    return labels[:-1] + f',le="{edge}"}}'


def _histogram_lines(name: str, hist: dict[str, Any], labels: str = "") -> list[str]:
    lines = [
        f"{name}_bucket{_bucket_labels(labels, _edge(edge))} {count}"
        for edge, count in zip(hist["edges"], hist["buckets"], strict=True)
    ]
    lines.append(f"{name}_bucket{_bucket_labels(labels, '+Inf')} {hist['count']}")
    lines.append(f"{name}_sum{labels} {_num(hist['sum'])}")
    lines.append(f"{name}_count{labels} {hist['count']}")
    return lines


def _slo(facts: dict[str, Any], daily_tokens: int, daily_cost: int) -> list[dict[str, Any]]:
    failed_ratio = _ratio(facts["failed"], facts["created"])
    mail = _ratio(facts["send_email_errors"], facts["send_email_calls"])
    mcp = _ratio(facts["mcp_errors"], facts["mcp_calls"])
    rows = [
        ("发消息建 run 的延迟 P95", "< 300ms", "没有单独记这一跳", None),
        ("run.created 成功率", "> 99.9%", "拒绝发生在写入之前，没有分母", None),
        ("普通 run 完成时间 P95", "< 60s", _seconds(facts["duration"]["p95"]), _under(facts["duration"]["p95"], 60)),
        ("普通 run 完成时间 P99", "< 120s", _seconds(facts["duration"]["p99"]), _under(facts["duration"]["p99"], 120)),
        ("run.failed 比例", "< 1%", _percent(failed_ratio), failed_ratio is None or failed_ratio < 0.01),
        ("send_email 错误率", "< 0.1%", _percent(mail), mail is None or mail < 0.001),
        ("MCP 错误率", "< 0.1%", _percent(mcp), mcp is None or mcp < 0.001),
        ("排队等待 P95", "< 10s", _seconds(facts["queue_lag"]["p95"]), _under(facts["queue_lag"]["p95"], 10)),
        ("排队等待 P99", "< 30s", _seconds(facts["queue_lag"]["p99"]), _under(facts["queue_lag"]["p99"], 30)),
        ("SSE 断线后用 after 补齐", "必须成立", "事件流按 after 再读", True),
        ("卡住的 run", "< 10", str(facts["stuck_runs"]), facts["stuck_runs"] < 10),
        ("单 org 每日费用", _budget_target(daily_tokens, daily_cost), _budget_value(facts, daily_tokens, daily_cost), _budget_ok(facts, daily_tokens, daily_cost)),
    ]
    return [{"name": name, "target": target, "value": value, "ok": ok} for name, target, value, ok in rows]


def _alerts(facts: dict[str, Any], daily_tokens: int, daily_cost: int) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    ratio = _ratio(facts["failed"], facts["created"])
    if ratio is not None and ratio >= 0.01:
        codes = "、".join(f"{item['code']} {item['count']}" for item in facts["failed_codes"]) or "没有 error_code"
        found.append({
            "signal": "run.failed 比例升高",
            "action": f"看 error_code 最高的几项：{codes}",
            "runbook": None,
        })
    if not _under(facts["queue_lag"]["p95"], 10) or not _under(facts["queue_lag"]["p99"], 30):
        found.append({"signal": "排队变长", "action": "先看 worker 还是下游，再决定扩容。", "runbook": "queue"})
    if not _under(facts["duration"]["p99"], 120):
        found.append({"signal": "完成时间 P99 变长", "action": "看 PLAN、子任务、模型和 ANSWER 哪一段拉长了。", "runbook": "stuck"})
    if facts["pending_jobs"] > 0 and facts["active_runs"] == 0:
        found.append({
            "signal": "待领任务还在，没有正在跑的 run",
            "action": "先看 worker 还是下游，再决定扩容。",
            "runbook": "queue",
        })
    if facts["stuck_runs"] >= 10:
        found.append({"signal": "卡住的 run 变多", "action": "看 lease_expires_at，跑清扫。", "runbook": "stuck"})
    if not _under_rate(facts["send_email_errors"], facts["send_email_calls"]):
        found.append({"signal": "send_email 错误变多", "action": "暂停发信，转人工。", "runbook": "side_effect"})
    if not _under_rate(facts["mcp_errors"], facts["mcp_calls"]):
        found.append({"signal": "MCP 错误变多", "action": "暂停 MCP，转人工。", "runbook": "side_effect"})
    if facts["model_rate_limited"] > 0:
        found.append({"signal": "模型 429 变多", "action": "降该 provider 的并发，延迟再试。", "runbook": "model"})
    selected = int(facts.get("route_selected_recent") or 0)
    fallback = int(facts.get("route_fallback_recent") or 0)
    if selected >= 5 and fallback / selected > 0.1:
        found.append({
            "signal": "降级调用占比升高",
            "action": (
                f"近 5 分钟 {fallback}/{selected} 次路由离开了首选模型。"
                "先看是厂商故障，还是内部错误被当成了可降级。"
            ),
            "runbook": "model",
        })
    if int(facts.get("plan_truncated_recent") or 0) > 0:
        found.append({
            "signal": "计划输出被截断",
            "action": "模型输出撞上了长度上限。看 plan 步骤和 model.output_truncated，让计划变短。",
            "runbook": "model",
        })
    if int(facts.get("model_internal_recent") or 0) > 0:
        found.append({
            "signal": "模型调用出现内部错误",
            "action": "这是代码错误，不重试、不计入供应商熔断。看 model.failed 的 cause_type。",
            "runbook": "model",
        })
    if facts["tool_timeouts"] > 0:
        found.append({
            "signal": "工具超时变多",
            "action": "降该工具并发。副作用超时走人工确认，不自动重试。",
            "runbook": None,
        })
    if not _budget_ok(facts, daily_tokens, daily_cost):
        found.append({
            "signal": "费用燃烧过快",
            "action": "看 max_model_calls，必要时拒绝新调用。",
            "runbook": None,
        })
    if facts.get("daily_unknown_usage_calls", 0):
        found.append({
            "signal": "模型用量不完整",
            "action": "核对厂商账单；已记录的费用和预算消耗可能偏低。",
            "runbook": None,
        })
    return found


def _pending_jobs() -> int:
    try:
        redis = Redis.from_url(celery_broker_url(), socket_connect_timeout=1, socket_timeout=1)
        try:
            return int(redis.llen(_QUEUE))
        finally:
            redis.close()
    except Exception:
        return 0


def _sse_connections() -> int:
    try:
        return max(int(client().get(_SSE_KEY) or 0), 0)
    except Exception:
        return 0


def _ratio(part: int, whole: int) -> float | None:
    if whole <= 0:
        return None
    return part / whole


def _under(p95: float | None, limit: float) -> bool:
    return p95 is None or p95 < limit


def _under_rate(errors: int, calls: int) -> bool:
    ratio = _ratio(errors, calls)
    return ratio is None or ratio < 0.001


def _seconds(p95: float | None) -> str:
    if p95 is None:
        return "没有样本"
    return f"{p95:.2f}s"


def _percent(ratio: float | None) -> str:
    if ratio is None:
        return "没有样本"
    return f"{ratio * 100:.2f}%"


def _budget_target(tokens: int, cost: int) -> str:
    if tokens <= 0 and cost <= 0:
        return "未设上限"
    parts = []
    if tokens > 0:
        parts.append(f"{tokens} token")
    if cost > 0:
        parts.append(f"{cost} 分")
    return "不超过 " + " / ".join(parts)


def _budget_value(facts: dict[str, Any], tokens: int, cost: int) -> str:
    unknown = facts.get("daily_unknown_usage_calls", 0)
    suffix = f"；{unknown} 次用量未知（实际费用可能更高）" if unknown else ""
    if tokens <= 0 and cost <= 0:
        return f"今日 {facts['daily_tokens']} token，{facts['daily_cost_cents']} 分{suffix}"
    return f"今日 {facts['daily_tokens']} token，{facts['daily_cost_cents']} 分{suffix}"


def _budget_ok(facts: dict[str, Any], tokens: int, cost: int) -> bool:
    over_tokens = tokens > 0 and facts["daily_tokens"] >= tokens
    over_cost = cost > 0 and facts["daily_cost_cents"] >= cost
    return not over_tokens and not over_cost


def _edge(value: float) -> str:
    if value >= 1 and value == int(value):
        return str(int(value))
    return f"{value:g}"


def _num(value: float) -> str:
    number = float(value)
    if number == int(number):
        return str(int(number))
    return f"{number:.6f}".rstrip("0")
