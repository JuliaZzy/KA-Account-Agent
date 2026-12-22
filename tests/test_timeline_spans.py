"""瀑布图纯函数。夹具按那条失败的 web_search 和它的查数兄弟 q1 的形状。"""

from datetime import UTC, datetime, timedelta

from backend.services.timeline import present_detail, rows_to_spans

T0 = datetime(2026, 12, 3, 7, 40, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def event(run_id, sequence, event_type, when, **payload):
    body = {
        "run_id": run_id,
        "sequence": sequence,
        "event_type": event_type,
        "created_at": when,
        "activity": None,
        "call_id": None,
        "model_call_id": None,
        "projected_from": None,
        "error_code": None,
    }
    body.update(payload)
    return body


def run(run_id, run_type, *, owner=None, status="succeeded", task_id=None, tool_name=None,
         created=0, queued=0, started=None, ended=None, error_code=None):
    return {
        "id": run_id,
        "run_type": run_type,
        "status": status,
        "owner_run_id": owner,
        "trace_id": f"trace-{run_id}",
        "created_at": at(created),
        "queued_at": at(queued),
        "started_at": None if started is None else at(started),
        "ended_at": None if ended is None else at(ended),
        "task_id": task_id,
        "tool_name": tool_name,
        "error_code": error_code,
    }


def step(run_id, index, step_type, status, start, end, error_code=None, name=""):
    return {
        "id": f"step-{run_id}-{index}",
        "run_id": run_id,
        "step_index": index,
        "step_type": step_type,
        "name": name or step_type,
        "status": status,
        "started_at": at(start),
        "ended_at": None if end is None else at(end),
        "error_code": error_code,
    }


def family(**overrides):
    body = {
        "root_run_id": "chat",
        "requested_run_id": "s1",
        "server_now": at(100),
        "truncated": False,
        "runs": [],
        "steps": [],
        "events": [],
        "model_calls": [],
        "tool_calls": [],
        "usage_records": [],
    }
    body.update(overrides)
    return body


def search_family(extra_events=None):
    chat = run("chat", "chat", created=0, queued=0, started=1, ended=90)
    report = run("report", "report", owner="chat", task_id="task_report_1", tool_name="report.draft",
                 created=2, queued=2, started=3, ended=80)
    search = run(
        "s1", "tool", owner="report", status="failed", task_id="s1", tool_name="web_search",
        created=4, queued=4, started=10, ended=40, error_code="PROVIDER_NETWORK",
    )
    events = [
        event("report", 1, "tool.started", at(4), activity={
            "span_id": "tool:s1", "label": "联网检索 供应商",
        }),
        event("s1", 3, "run.started", at(6)),
        event("s1", 5, "recovery.decided", at(8), error_code="PROVIDER_NETWORK"),
        event("s1", 6, "tool.failed", at(9), activity={
            "span_id": "tool:tcall_s1", "parent_span_id": "tool:s1", "label": "联网检索未成功（服务繁忙）",
        }),
        event("s1", 8, "run.retry_scheduled", at(10), activity={
            "span_id": "retry:s1:1", "label": "模型服务繁忙，稍后自动重试",
        }),
        event("s1", 10, "run.started", at(16)),
        event("s1", 12, "recovery.decided", at(18), error_code="PROVIDER_NETWORK"),
        event("s1", 14, "run.retry_scheduled", at(20), activity={
            "span_id": "retry:s1:2", "label": "模型服务繁忙，稍后自动重试",
        }),
        event("s1", 16, "run.started", at(28)),
        event("s1", 20, "run.failed", at(40)),
    ]
    if extra_events:
        events.extend(extra_events)
    return family(
        runs=[chat, report, search],
        steps=[
            step("s1", 1, "tool", "failed", 6, 9, "PROVIDER_NETWORK"),
            step("s1", 2, "tool", "failed", 16, 19, "PROVIDER_NETWORK"),
            step("s1", 3, "tool", "failed", 28, 40, "PROVIDER_NETWORK"),
        ],
        events=events,
        tool_calls=[{
            "id": "tcall_s1",
            "run_id": "s1",
            "tool_name": "web_search",
            "status": "failed",
            "latency_ms": 0,
            "started_at": at(7),
            "ended_at": at(9),
            "created_at": at(7),
            "error_code": "PROVIDER_NETWORK",
        }],
    )


def kinds(body, run_id=None):
    spans = body["spans"]
    if run_id is not None:
        spans = [span for span in spans if span["runId"] == run_id]
    return [span["kind"] for span in spans]


def test_failed_web_search_builds_queue_steps_waits_and_tool():
    body = rows_to_spans(search_family())
    own = [span for span in body["spans"] if span["runId"] == "s1"]
    assert [span["kind"] for span in own].count("queue") == 1
    assert [span["kind"] for span in own].count("step") == 3
    assert [span["kind"] for span in own].count("wait") == 2
    assert [span["kind"] for span in own].count("tool") == 1
    search = next(span for span in body["spans"] if span["id"] == "run:s1")
    assert search["name"] == "联网检索 供应商"
    assert search["parentId"] == "run:report"
    tool = next(span for span in own if span["kind"] == "tool")
    assert tool["parentId"] == "step:s1:1"
    assert tool["errorCode"] == "PROVIDER_NETWORK"
    assert tool["label"] == "联网检索未成功（服务繁忙）"
    waits = [span for span in own if span["kind"] == "wait"]
    assert [span["id"] for span in waits] == ["wait:s1:1", "wait:s1:2"]
    assert waits[0]["errorCode"] == "PROVIDER_NETWORK"
    assert waits[0]["status"] == "error"
    assert waits[0]["parentId"] == "run:s1"


def test_successful_query_hangs_model_and_tool_on_the_step():
    query = run("q1", "data", owner="chat", task_id="q1", tool_name="data.query",
                created=1, queued=1, started=2, ended=20)
    body = rows_to_spans(family(
        root_run_id="chat",
        requested_run_id="q1",
        runs=[
            run("chat", "chat", created=0, queued=0, started=1, ended=30),
            query,
        ],
        steps=[step("q1", 1, "model", "succeeded", 2, 20, name="data")],
        events=[
            event("q1", 2, "run.started", at(2)),
            event("chat", 3, "tool.started", at(1), activity={"span_id": "tool:q1", "label": "查询订单"}),
            event("q1", 4, "model.route_selected", at(2.5), decision="selected", reason="preferred",
                  selected_model="deepseek"),
            event("q1", 5, "model.started", at(3), call_id="call-q1", activity={"label": "正在查询"}),
            event("q1", 6, "model.completed", at(8), call_id="call-q1", model_call_id="mcall_q1"),
            event("q1", 7, "tool.completed", at(12), activity={
                "span_id": "tool:tcall_q1", "label": "已查询",
            }),
        ],
        model_calls=[{
            "id": "mcall_q1",
            "run_id": "q1",
            "provider": "deepseek",
            "model": "deepseek-chat",
            "status": "succeeded",
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "latency_ms": 5000,
            "created_at": at(8),
            "error_code": None,
        }],
        tool_calls=[{
            "id": "tcall_q1",
            "run_id": "q1",
            "tool_name": "data.query",
            "status": "succeeded",
            "latency_ms": 0,
            "started_at": at(10),
            "ended_at": at(12),
            "created_at": at(10),
            "error_code": None,
        }],
        usage_records=[{
            "run_id": "q1",
            "model": "deepseek-chat",
            "created_at": at(8),
            "estimated_cost_cents": 2,
            "prompt_tokens": 10,
            "completion_tokens": 4,
        }],
    ))
    model = next(span for span in body["spans"] if span["kind"] == "model")
    tool = next(span for span in body["spans"] if span["kind"] == "tool")
    assert model["parentId"] == "step:q1:1"
    assert tool["parentId"] == "step:q1:1"
    assert model["approx"] is False
    assert model["startedAt"] == at(3)
    assert model["attrs"]["routeReason"] == "preferred"
    assert model["attrs"]["prompt_tokens"] == 10
    assert model["attrs"]["costCents"] == 2
    assert next(span for span in body["spans"] if span["id"] == "run:q1")["name"] == "查询订单"


def test_projected_copies_do_not_add_spans():
    plain = rows_to_spans(search_family())
    copied = rows_to_spans(search_family(extra_events=[
        event("report", 9, "run.retry_scheduled", at(10), projected_from="s1", activity={
            "span_id": "retry:s1:1", "label": "模型服务繁忙，稍后自动重试",
        }),
        event("report", 11, "model.started", at(11), projected_from="s1", call_id="copied-call"),
    ]))
    assert [span["id"] for span in copied["spans"]] == [span["id"] for span in plain["spans"]]


def test_open_run_and_unfinished_wait_stay_running():
    body = rows_to_spans(family(
        root_run_id="chat",
        requested_run_id="chat",
        server_now=at(50),
        runs=[run("chat", "chat", status="running", created=0, queued=0, started=1, ended=None)],
        events=[
            event("chat", 2, "run.started", at(1)),
            event("chat", 4, "run.retry_scheduled", at(5), activity={
                "span_id": "retry:chat:1", "label": "正在排队等待模型资源",
            }),
        ],
    ))
    chat = next(span for span in body["spans"] if span["id"] == "run:chat")
    wait = next(span for span in body["spans"] if span["kind"] == "wait")
    assert chat["endedAt"] is None and chat["status"] == "running"
    assert wait["endedAt"] is None and wait["status"] == "running"


def test_duration_prefers_timestamps_and_falls_back_to_latency():
    body = rows_to_spans(family(
        root_run_id="s1",
        requested_run_id="s1",
        runs=[run("s1", "tool", created=0, queued=0, started=1, ended=20)],
        events=[event("s1", 1, "run.started", at(1))],
        tool_calls=[
            {
                "id": "tcall_timed",
                "run_id": "s1",
                "tool_name": "web_search",
                "status": "failed",
                "latency_ms": 0,
                "started_at": at(2),
                "ended_at": at(5),
                "created_at": at(2),
                "error_code": "PROVIDER_NETWORK",
            },
            {
                "id": "tcall_latency",
                "run_id": "s1",
                "tool_name": "web_search",
                "status": "succeeded",
                "latency_ms": 40,
                "started_at": None,
                "ended_at": None,
                "created_at": at(6),
                "error_code": None,
            },
        ],
        model_calls=[{
            "id": "mcall_late",
            "run_id": "s1",
            "provider": "deepseek",
            "model": "deepseek-chat",
            "status": "succeeded",
            "prompt_tokens": 1,
            "completion_tokens": 1,
            "latency_ms": 250,
            "created_at": at(9),
            "error_code": None,
        }],
    ))
    timed = next(span for span in body["spans"] if span["id"] == "tool:tcall_timed")
    fallback = next(span for span in body["spans"] if span["id"] == "tool:tcall_latency")
    estimated = next(span for span in body["spans"] if span["kind"] == "model")
    assert timed["durationMs"] == 3000
    assert fallback["durationMs"] == 40
    assert estimated["approx"] is True
    assert estimated["startedAt"] == at(9) - timedelta(milliseconds=250)


def test_model_span_count_matches_started_call_ids():
    body = rows_to_spans(family(
        root_run_id="q1",
        requested_run_id="q1",
        runs=[run("q1", "data", created=0, queued=0, started=1, ended=10)],
        events=[
            event("q1", 1, "model.started", at(1), call_id="a"),
            event("q1", 2, "model.completed", at(2), call_id="a", model_call_id="mcall_a"),
            event("q1", 3, "model.started", at(3), call_id="a"),
            event("q1", 4, "model.started", at(4), call_id="b"),
            event("q1", 5, "model.completed", at(5), call_id="b", model_call_id="mcall_b"),
        ],
        model_calls=[
            {"id": "mcall_a", "run_id": "q1", "model": "m", "provider": "p", "status": "succeeded",
             "prompt_tokens": 1, "completion_tokens": 1, "latency_ms": 10, "created_at": at(2), "error_code": None},
            {"id": "mcall_b", "run_id": "q1", "model": "m", "provider": "p", "status": "succeeded",
             "prompt_tokens": 1, "completion_tokens": 1, "latency_ms": 10, "created_at": at(5), "error_code": None},
        ],
    ))
    models = [span for span in body["spans"] if span["kind"] == "model"]
    assert len(models) == 2
    assert {span["id"] for span in models} == {"model:a", "model:b"}


def test_siblings_are_time_ordered_and_depth_is_preorder():
    body = rows_to_spans(family(
        root_run_id="chat",
        requested_run_id="chat",
        runs=[
            run("chat", "chat", created=0, queued=0, started=1, ended=30),
            run("late", "tool", owner="chat", task_id="b", created=10, queued=10, started=11, ended=12),
            run("early", "tool", owner="chat", task_id="a", created=3, queued=3, started=4, ended=5),
        ],
        events=[
            event("chat", 1, "run.started", at(1)),
            event("chat", 2, "tool.started", at(3), activity={"span_id": "tool:a", "label": "先"}),
            event("chat", 3, "tool.started", at(10), activity={"span_id": "tool:b", "label": "后"}),
        ],
    ))
    ids = [span["id"] for span in body["spans"]]
    assert ids.index("run:chat") < ids.index("run:early") < ids.index("run:late")
    early = next(span for span in body["spans"] if span["id"] == "run:early")
    assert early["depth"] == 1
    assert early["parentId"] == "run:chat"
    assert body["spans"][0]["depth"] == 0


def test_error_code_marks_a_succeeded_run_and_a_retry():
    body = rows_to_spans(family(
        root_run_id="chat",
        requested_run_id="q1",
        runs=[
            run("chat", "chat", created=0, queued=0, started=1, ended=40),
            run("q1", "data", owner="chat", status="succeeded", task_id="q1", tool_name="data.query",
                created=2, queued=2, started=3, ended=30, error_code="NO_RUN_SEAT"),
        ],
        events=[
            event("q1", 2, "run.started", at(3)),
            event("q1", 4, "run.retry_scheduled", at(8), error_code="NO_RUN_SEAT", kind="capacity", activity={
                "span_id": "retry:q1:1", "label": "服务暂时不可用，自动重试中",
            }),
            event("q1", 6, "run.started", at(12)),
            event("q1", 8, "run.retry_scheduled", at(16), kind="capacity", activity={
                "span_id": "retry:q1:2", "label": "服务暂时不可用，自动重试中",
            }),
            event("q1", 10, "run.started", at(20)),
        ],
    ))
    query = next(span for span in body["spans"] if span["id"] == "run:q1")
    waits = [span for span in body["spans"] if span["kind"] == "wait"]
    assert query["status"] == "ok"
    assert query["errorCode"] is None
    assert query["rawStatus"] == "succeeded"
    assert [span["name"] for span in waits] == ["正在排队等待模型资源", "正在排队等待模型资源"]
    assert [span["errorCode"] for span in waits] == ["NO_RUN_SEAT", "NO_RUN_SEAT"]
    assert [span["status"] for span in waits] == ["error", "error"]
    assert body["summary"]["errorCount"] == 2


def test_secret_keys_are_exact_and_large_bodies_are_marked_truncated():
    shown = present_detail({"tokens_in": 12, "token": "sekrit", "nested": {"password": "x"}})
    assert shown["detail"]["tokens_in"] == 12
    assert shown["detail"]["token"] == "<redacted>"
    assert shown["detail"]["nested"]["password"] == "<redacted>"
    assert shown["truncated"] is False
    huge = present_detail({"request_json": {"prompt": "x" * 70_000, "tokens_in": 3, "token": "sekrit"}})
    assert huge["truncated"] is True
    assert huge["bytes"] > 64 * 1024
    assert huge["detail"]["request_json"]["tokens_in"] == 3
    assert huge["detail"]["request_json"]["token"] == "<redacted>"
