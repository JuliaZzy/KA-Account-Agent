"""阶段 0 样本夹具。只核对结构，不改运行时行为。"""

from __future__ import annotations

import json
from pathlib import Path

from backend.report.turn import (
    chart_schema,
    code_wizard_schema,
    code_wizards_schema,
    plan_schema,
    review_schema,
    revise_schema,
    section_schema,
)

FIXTURE = Path(__file__).parent / "fixtures" / "activity_report_20261126.json"
PARENT = "run_1ebd6692f8d34cd9bdc2b951be4eff52"
REPORT = "run_7445711a0c9c4833b04e9c8c9cccea72"
REPORT_TASK = "report_2025"


def _load() -> dict:
    return json.loads(FIXTURE.read_text())


def test_report_schemas_name_the_activity_key():
    """schema 名能传到 call_model。正文和审稿的名字不在注册表里，要再查 purpose。"""
    assert plan_schema()["name"] == "report_plan"
    assert chart_schema()["name"] == "report_charts"
    assert code_wizard_schema()["name"] == "code_wizard"
    assert code_wizards_schema()["name"] == "code_wizards"
    assert section_schema()["name"] == "report_section"
    assert review_schema()["name"] == "report_review"
    assert revise_schema()["name"] == "report_revise"


def test_query_and_search_spans_hang_under_the_report_task():
    data = _load()
    runs = {row["id"]: row for row in data["runs"]}
    assert runs[REPORT]["task_id"] == REPORT_TASK
    assert runs[REPORT]["tool_name"] == "report.draft"
    assert runs[REPORT]["owner_run_id"] == PARENT

    queries = [row for row in data["runs"] if row.get("tool_name") == "data.query"]
    searches = [row for row in data["runs"] if row.get("tool_name") == "web_search"]
    assert {row["task_id"] for row in queries} == {f"q{i}" for i in range(1, 7)}
    assert {row["task_id"] for row in searches} == {"s1", "s2", "s3"}
    assert all(row["owner_run_id"] == REPORT for row in queries + searches)

    tools = [
        row for row in data["events"]
        if row["run_id"] == REPORT and row["event_type"] in {"tool.started", "tool.completed", "tool.failed"}
        and row.get("tool_name") in {"data.query", "web_search"}
    ]
    assert {row["task_id"] for row in tools if row.get("tool_name") == "data.query"} == {f"q{i}" for i in range(1, 7)}
    assert {row["task_id"] for row in tools if row.get("tool_name") == "web_search"} == {"s1", "s2", "s3"}
    failed = [row["task_id"] for row in tools if row["event_type"] == "tool.failed"]
    assert sorted(failed) == ["s1", "s2", "s3"]

    drafted = [
        row for row in data["events"]
        if row["run_id"] == PARENT and row["event_type"] == "tool.started" and row.get("tool_name") == "report.draft"
    ]
    assert [row["task_id"] for row in drafted] == [REPORT_TASK]
