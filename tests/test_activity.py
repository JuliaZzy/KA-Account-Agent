"""阶段 1：activity 协议。不改 run 状态机。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from backend.llm.routing import ROUTES
from backend.services.activity import (
    HIDDEN_PURPOSES,
    MODEL_LABELS,
    PUBLIC_ACTIVITY_KEYS,
    build_activity,
)
from backend.services.run_service import _public_event, list_events

FIXTURE = Path(__file__).parent / "fixtures" / "activity_report_20261126.json"
REPORT = "run_7445711a0c9c4833b04e9c8c9cccea72"
REPORT_TASK = "report_2025"

NOW = datetime(2026, 11, 26, tzinfo=UTC)


def test_every_route_purpose_is_drawn_or_hidden():
    missing = sorted(name for name in ROUTES if name not in MODEL_LABELS and name not in HIDDEN_PURPOSES)
    assert missing == []


def test_schema_name_wins_and_section_falls_through_to_purpose():
    plan = build_activity(
        "model.started",
        {"call_id": "c1", "activity_key": "report_plan", "purpose": "report.optional"},
        now=NOW, run_id="run", parent_span_id=f"tool:{REPORT_TASK}",
    )
    assert plan is not None
    assert plan["label"] == "正在规划月报结构"
    assert plan["span_id"] == "model:c1"
    assert plan["parent_span_id"] == f"tool:{REPORT_TASK}"

    done = build_activity(
        "model.completed",
        {"call_id": "c1", "activity_key": "report_plan", "purpose": "report.optional"},
        now=NOW, run_id="run", parent_span_id=f"tool:{REPORT_TASK}",
    )
    assert done is not None
    assert done["span_id"] == plan["span_id"]
    assert done["status"] == "done"
    assert done["label"] == "已规划月报结构"

    section = build_activity(
        "model.started",
        {"call_id": "c2", "activity_key": "report_section", "purpose": "report.write"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert section is not None and section["label"] == "正在撰写月报"

    revise = build_activity(
        "model.started",
        {
            "call_id": "c4",
            "activity_key": "report_revise",
            "purpose": "report.revise",
            "sections": ["关键指标", "业绩表现"],
        },
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert revise is not None and revise["label"] == "正在修改关键指标、业绩表现章节"
    revised = build_activity(
        "model.completed",
        {
            "call_id": "c4",
            "activity_key": "report_revise",
            "purpose": "report.revise",
            "sections": ["关键指标", "业绩表现"],
        },
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert revised is not None and revised["label"] == "已修改关键指标、业绩表现章节"
    bare = build_activity(
        "model.started",
        {"call_id": "c5", "activity_key": "report_revise", "purpose": "report.revise"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert bare is not None and bare["label"] == "正在修改月报"
    review = build_activity(
        "model.started",
        {"call_id": "c6", "activity_key": "report_review", "purpose": "report.review"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert review is not None and review["label"] == "正在审阅月报"
    assert build_activity(
        "model.started",
        {"call_id": "c3", "activity_key": "memory.fold", "purpose": "memory.fold"},
        now=NOW, run_id="run", parent_span_id=None,
    ) is None


def test_budget_failure_is_its_own_span():
    failed = build_activity(
        "model.failed",
        {"call_id": "budget-1", "activity_key": "data.react", "purpose": "data.react", "error_kind": "budget"},
        now=NOW, run_id="run", parent_span_id="tool:q1",
    )
    assert failed is not None
    assert failed["span_id"] == "model:budget-1"
    assert failed["status"] == "failed"
    assert failed["label"] == "数据分析未成功（已达本次运行上限）"


def test_search_failure_uses_the_kind_not_the_raw_error():
    failed = build_activity(
        "tool.failed",
        {
            "tool_name": "web_search",
            "task_id": "s1",
            "error": "authentication HTTP 403 from bocha web-search",
            "error_kind": "authentication",
            "query": "2026年10月红牛销量",
        },
        now=NOW, run_id="run", parent_span_id=f"tool:{REPORT_TASK}",
    )
    assert failed is not None
    assert failed["label"] == "联网检索未成功（服务暂不可用）"
    assert "HTTP" not in failed["label"]
    assert failed["noun"] == "联网检索"


def test_query_label_clips_the_object_and_drops_sql():
    labeled = build_activity(
        "tool.started",
        {"tool_name": "data.query", "task_id": "q1", "question": "2026年10月红牛各渠道采购金额合计超过二十四字"},
        now=NOW, run_id="run", parent_span_id=f"tool:{REPORT_TASK}",
    )
    assert labeled is not None
    assert labeled["label"].endswith("…")
    assert len(labeled["label"]) <= len("正在查询 ") + 24 + 1
    skipped = build_activity(
        "tool.started",
        {"tool_name": "data.query", "task_id": "q2", "question": "select amount from orders"},
        now=NOW, run_id="run", parent_span_id=f"tool:{REPORT_TASK}",
    )
    assert skipped is not None and skipped["label"] == "正在查询"


def test_capacity_retry_says_it_is_waiting_for_a_seat():
    activity = build_activity(
        "run.retry_scheduled",
        {
            "kind": "capacity",
            "error": {"kind": "infrastructure", "code": "NO_RUN_SEAT", "message": "no running seat"},
        },
        now=NOW, run_id="run_child", parent_span_id=None,
    )
    assert activity is not None
    assert activity["label"] == "正在排队等待模型资源"


def test_retry_sentence_uses_seconds_without_publishing_available_at():
    when = (NOW + timedelta(seconds=8)).isoformat()
    activity = build_activity(
        "run.retry_scheduled",
        {"available_at": when, "error": {"kind": "timeout", "message": "raw"}, "attempts": 2},
        now=NOW, run_id="run_child", parent_span_id="tool:q1",
    )
    assert activity is not None
    assert activity["label"] == "模型服务繁忙，约 8 秒后自动重试"
    assert activity["span_id"] == "retry:run_child:2"
    assert "available_at" not in activity
    assert "raw" not in activity["label"]


def test_public_frame_keeps_only_the_whitelist():
    row = {
        "event_type": "tool.failed",
        "payload_json": {
            "display": "联网检索未成功（服务暂不可用）",
            "activity": {"span_id": "tool:s1", "label": "联网检索未成功（服务暂不可用）"},
            "error_kind": "authentication",
            "tool_name": "web_search",
            "task_id": "s1",
            "error": "authentication HTTP 403 from bocha web-search",
            "error_json": {"traceback": "secret"},
            "traceback": "secret",
            "exc_type": "HTTPError",
            "activity_key": "web_search",
            "purpose": "report.optional",
            "available_at": "2026-11-26T00:00:00+00:00",
        },
    }
    public = _public_event(row)["payload_json"]
    assert set(public) <= PUBLIC_ACTIVITY_KEYS
    assert "error" not in public
    assert "traceback" not in public
    assert "activity_key" not in public
    assert "HTTP" not in json.dumps(public, ensure_ascii=False)
    assert public["activity"]["span_id"] == "tool:s1"


def test_fixture_tool_spans_connect_to_the_root():
    data = json.loads(FIXTURE.read_text())
    runs = {row["id"]: row for row in data["runs"]}
    spans: dict[str, dict] = {}
    for event in data["events"]:
        if event["event_type"] not in {"tool.started", "tool.completed", "tool.failed"}:
            continue
        if not event.get("task_id") or not event.get("tool_name"):
            continue
        task_id = runs[event["run_id"]].get("task_id")
        parent = f"tool:{task_id}" if task_id else None
        activity = build_activity(
            event["event_type"], event, now=NOW, run_id=event["run_id"], parent_span_id=parent,
        )
        if activity is None:
            continue
        previous = spans.get(activity["span_id"])
        if previous is None or event["sequence"] >= previous["_sequence"]:
            spans[activity["span_id"]] = {**activity, "_sequence": event["sequence"]}

    assert spans[f"tool:{REPORT_TASK}"]["parent_span_id"] is None
    for index in range(1, 7):
        assert spans[f"tool:q{index}"]["parent_span_id"] == f"tool:{REPORT_TASK}"
    for name in ("s1", "s2", "s3"):
        assert spans[f"tool:{name}"]["parent_span_id"] == f"tool:{REPORT_TASK}"
        assert spans[f"tool:{name}"]["status"] == "failed"
    for span in spans.values():
        seen: set[str] = set()
        parent = span["parent_span_id"]
        while parent:
            assert parent not in seen
            seen.add(parent)
            assert parent in spans
            parent = spans[parent]["parent_span_id"]
    report_events = [
        row for row in data["events"]
        if row["run_id"] == REPORT and row["event_type"] == "tool.completed" and not row.get("task_id")
    ]
    assert report_events
    assert build_activity(
        "tool.completed", report_events[0], now=NOW, run_id=REPORT, parent_span_id=f"tool:{REPORT_TASK}",
    ) is None


def test_a_child_tool_span_is_copied_onto_the_parent_without_the_raw_error(make_db):
    db = make_db("activity-project")
    db.upsert_distributor("org-1", "Org 1")
    db.upsert_user("user-1", "org-1", "User 1")
    parent, _ = db.create_agent_run("org-1", "user-1", "chat", "activity-parent", {"message": "hi"})
    report, _ = db.create_agent_run(
        "org-1", "user-1", "report", "activity-report",
        {"task_id": REPORT_TASK}, owner_run_id=parent["id"],
    )
    db.append_run_event("org-1", report["id"], "tool.failed", {
        "tool_name": "web_search",
        "task_id": "s1",
        "query": "红牛",
        "error": "authentication HTTP 403 from bocha",
        "error_kind": "authentication",
    })
    stored = next(
        row for row in db.list_run_events("org-1", report["id"]) or []
        if row["event_type"] == "tool.failed"
    )
    assert stored["payload_json"]["activity"]["span_id"] == "tool:s1"
    assert stored["payload_json"]["activity"]["parent_span_id"] == f"tool:{REPORT_TASK}"
    assert stored["payload_json"]["activity"]["label"] == "联网检索未成功（服务暂不可用）"
    assert "HTTP" in stored["payload_json"]["error"]

    public = [
        row for row in list_events(db, "org-1", parent["id"])
        if row["event_type"] == "tool.failed"
    ]
    assert len(public) == 1
    assert public[0]["payload_json"]["activity"]["span_id"] == "tool:s1"
    assert public[0]["payload_json"]["activity"]["parent_span_id"] == f"tool:{REPORT_TASK}"
    assert "error" not in public[0]["payload_json"]
    assert "HTTP" not in json.dumps(public[0]["payload_json"], ensure_ascii=False)


def test_a_planner_title_is_the_group_label_and_a_missing_one_uses_the_registry():
    titled = build_activity(
        "tool.started",
        {"tool_name": "report.draft", "task_id": "r", "title": "生成10月月报"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert titled is not None
    assert titled["label"] == "生成10月月报"
    assert titled["noun"] == "生成报告"
    done = build_activity(
        "tool.completed",
        {"tool_name": "report.draft", "task_id": "r", "title": "生成10月月报"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert done is not None and done["label"] == "生成10月月报"
    failed = build_activity(
        "tool.failed",
        {"tool_name": "report.draft", "task_id": "r", "title": "生成10月月报", "error_kind": "tool_error"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert failed is not None and failed["label"].startswith("生成报告未成功")
    plain = build_activity(
        "tool.started",
        {"tool_name": "report.draft", "task_id": "r"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert plain is not None and plain["label"] == "正在生成报告"
    drafted = build_activity(
        "tool.completed",
        {"tool_name": "po.draft", "task_id": "p", "title": "确认并下达采购单"},
        now=NOW, run_id="run", parent_span_id=None,
    )
    assert drafted is not None
    assert drafted["label"] == "已起草采购单"
    assert drafted["noun"] == "起草采购单"


def test_route_events_stay_on_the_run_that_emitted_them(make_db):
    """监控数的是原事件。父 run 不再保存 route / quality gate 的抄本。model.started 仍抄。"""
    db = make_db("activity-route")
    db.upsert_distributor("org-1", "Org 1")
    db.upsert_user("user-1", "org-1", "User 1")
    parent, _ = db.create_agent_run("org-1", "user-1", "chat", "activity-route-parent", {"message": "hi"})
    child, _ = db.create_agent_run(
        "org-1", "user-1", "report", "activity-route-child",
        {"task_id": REPORT_TASK}, owner_run_id=parent["id"],
    )
    db.append_run_event("org-1", child["id"], "model.route_selected", {"route_task": "report.write"})
    db.append_run_event("org-1", child["id"], "model.quality_gate_failed", {"route_task": "report.write"})
    db.append_run_event("org-1", child["id"], "model.started", {"purpose": "report.write", "call_id": "c1"})

    parent_types = [row["event_type"] for row in db.list_run_events("org-1", parent["id"]) or []]
    assert "model.route_selected" not in parent_types
    assert "model.quality_gate_failed" not in parent_types
    copied = [
        row for row in db.list_run_events("org-1", parent["id"]) or []
        if row["event_type"] == "model.started"
    ]
    assert len(copied) == 1
    assert copied[0]["payload_json"]["projected_from"] == child["id"]
    child_types = [row["event_type"] for row in db.list_run_events("org-1", child["id"]) or []]
    assert "model.route_selected" in child_types
    assert "model.quality_gate_failed" in child_types
