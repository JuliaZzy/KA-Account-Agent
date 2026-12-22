"""Run-list alerts stay off the run status. A finished chat can still carry a tool failure."""

from backend.services.run_alerts import attach_run_alerts


def test_child_tool_failure_alerts_the_chat_and_the_child():
    chat = {"id": "run-chat", "status": "succeeded", "error_json": None}
    child = {"id": "run-tool", "status": "succeeded", "error_json": None}
    calls = [{
        "run_id": "run-tool",
        "owner_run_id": "run-chat",
        "tool_name": "web_search",
        "status": "failed",
        "error_json": {
            "code": "PROVIDER_AUTHENTICATION",
            "message": "authentication HTTP 403 from bocha web-search",
        },
        "result_json": {},
    }]
    listed = attach_run_alerts([chat, child], calls)
    assert listed[0]["status"] == "succeeded"
    assert listed[0]["alerts"] == [{
        "code": "PROVIDER_AUTHENTICATION",
        "message": "authentication HTTP 403 from bocha web-search",
        "tool_name": "web_search",
        "run_id": "run-tool",
        "step_id": None,
        "level": "warning",
    }]
    assert listed[1]["alerts"] == listed[0]["alerts"]


def test_mcp_text_on_a_succeeded_call_is_a_warning():
    chat = {"id": "run-chat", "status": "succeeded", "error_json": {}}
    calls = [{
        "run_id": "run-tool",
        "owner_run_id": "run-chat",
        "tool_name": "socialcrawl_find",
        "status": "succeeded",
        "error_json": {},
        "result_json": {"ok": True, "data": {"text": "MCP error -32602: Invalid arguments"}},
    }]
    listed = attach_run_alerts([chat], calls)
    alert = listed[0]["alerts"][0]
    assert alert["level"] == "warning"
    assert alert["code"] == "TOOL_VALIDATION_ERROR"
    assert alert["tool_name"] == "socialcrawl_find"


def test_a_succeeded_run_does_not_keep_a_seat_error_as_an_alert():
    run = {
        "id": "run-query",
        "status": "succeeded",
        "error_json": {"code": "NO_RUN_SEAT", "message": "no running seat"},
    }
    listed = attach_run_alerts([run], [])
    assert listed[0]["status"] == "succeeded"
    assert listed[0]["alerts"] == []


def test_run_error_json_is_its_own_alert():
    run = {
        "id": "run-failed",
        "status": "failed",
        "error_json": {"code": "TIMEOUT", "message": "timed out"},
    }
    listed = attach_run_alerts([run], [])
    assert listed[0]["alerts"] == [{
        "code": "TIMEOUT",
        "message": "timed out",
        "tool_name": None,
        "run_id": "run-failed",
        "step_id": None,
        "level": "error",
    }]


def test_failed_step_alerts_the_owner_without_changing_status():
    chat = {"id": "run-chat", "status": "succeeded", "error_json": None}
    child = {"id": "run-tool", "status": "succeeded", "error_json": None}
    steps = [{
        "id": "step-1",
        "run_id": "run-tool",
        "owner_run_id": "run-chat",
        "name": "model",
        "status": "failed",
        "input_json": {"purpose": "contract.extract"},
        "error_json": {"message": "COST_BUDGET_EXCEEDED"},
    }]
    listed = attach_run_alerts([chat, child], [], steps)
    assert listed[0]["status"] == "succeeded"
    assert listed[0]["alerts"] == [{
        "code": "COST_BUDGET_EXCEEDED",
        "message": "COST_BUDGET_EXCEEDED",
        "tool_name": "contract.extract",
        "run_id": "run-tool",
        "step_id": "step-1",
        "level": "warning",
    }]
    assert listed[1]["alerts"] == listed[0]["alerts"]


def test_failed_model_call_alerts_a_succeeded_child():
    chat = {"id": "run-chat", "status": "succeeded", "error_json": None}
    child = {"id": "run-report", "status": "succeeded", "error_json": None}
    calls = [{
        "id": "mcall-1",
        "run_id": "run-report",
        "owner_run_id": "run-chat",
        "step_id": "step-1",
        "status": "failed",
        "model": "deepseek-flash",
        "schema_name": "report_section",
        "error_json": {"code": "INVALID_JSON", "message": "model did not return valid JSON"},
    }]
    listed = attach_run_alerts([chat, child], [], [], calls)
    assert listed[0]["status"] == "succeeded"
    assert listed[1]["status"] == "succeeded"
    assert listed[1]["alerts"] == [{
        "code": "INVALID_JSON",
        "message": "model did not return valid JSON",
        "tool_name": "report_section",
        "run_id": "run-report",
        "step_id": "step-1",
        "level": "warning",
    }]
    assert listed[0]["alerts"] == listed[1]["alerts"]


def test_old_failed_event_picks_up_the_step_error():
    from backend.services.run_alerts import annotate_failed_events

    events = [{
        "event_type": "step.failed",
        "payload_json": {"status": "failed", "step_id": "step-1", "step_index": 7},
    }]
    annotated = annotate_failed_events(events, {"step-1": {"message": "COST_BUDGET_EXCEEDED"}})
    assert annotated[0]["payload_json"]["error"] == {"message": "COST_BUDGET_EXCEEDED"}
    assert events[0]["payload_json"].get("error") is None
