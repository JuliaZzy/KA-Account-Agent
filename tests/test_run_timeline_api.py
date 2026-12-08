"""开发者时间线的 HTTP 面。鉴权和 TestClient 与 test_run_api 相同。"""

from __future__ import annotations

from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import event

from backend.db import utcnow
from backend.main import create_app
from tests.test_run_api import BODY, HEADERS, _db

_BIG = {
    "input_json", "output_json", "args_json", "result_json", "request_json", "response_json",
}


def _keys(value, found: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            found.add(key)
            _keys(item, found)
    elif isinstance(value, list):
        for item in value:
            _keys(item, found)


def _family(db):
    chat, _ = db.create_agent_run("org-1", "user-1", "chat", "tl-chat", {"message": "hi"})
    report, _ = db.create_agent_run(
        "org-1", "user-1", "report", "tl-report",
        {"task_id": "task_report_1", "tool_name": "report.draft"},
        owner_run_id=chat["id"],
    )
    child, _ = db.create_agent_run(
        "org-1", "user-1", "tool", "tl-child",
        {"task_id": "s1", "tool_name": "web_search"},
        owner_run_id=report["id"],
    )
    db.append_run_event("org-1", report["id"], "tool.started", {
        "tool_name": "web_search", "task_id": "s1", "tool_call_id": "owner-s1",
    })
    return chat, report, child


def test_timeline_from_a_child_matches_the_root(make_db):
    db = _db(make_db, "timeline-family")
    client = TestClient(create_app(db))
    chat, _report, child = _family(db)
    poison, _ = db.create_agent_run(
        "org-2", "user-2", "tool", "tl-poison", {"task_id": "p"}, owner_run_id=chat["id"],
    )
    root = client.get(f"/runs/{chat['id']}/timeline", headers=HEADERS)
    leaf = client.get(f"/runs/{child['id']}/timeline", headers=HEADERS)
    assert root.status_code == 200
    assert leaf.status_code == 200
    assert root.json()["rootRunId"] == chat["id"]
    assert leaf.json()["rootRunId"] == chat["id"]
    assert {span["id"] for span in root.json()["spans"]} == {span["id"] for span in leaf.json()["spans"]}
    assert all(span["runId"] != poison["id"] for span in root.json()["spans"])
    found: set[str] = set()
    _keys(root.json(), found)
    assert found.isdisjoint(_BIG)

    hidden = client.get(f"/runs/{chat['id']}/timeline", headers={"X-User-Id": "user-2"})
    assert hidden.status_code == 404
    missing = client.get(f"/runs/{chat['id']}/spans/model:nope", headers={"X-User-Id": "user-2"})
    assert missing.status_code == 404


def test_span_detail_redacts_secrets_and_truncates_a_large_request(make_db):
    db = _db(make_db, "timeline-detail")
    client = TestClient(create_app(db))
    created = client.post("/runs", json={**BODY, "idempotency_key": "tl-detail"}, headers=HEADERS)
    run_id = created.json()["id"]
    assert db.claim_chat_turn(run_id, "worker-a", utcnow() + timedelta(minutes=5)) is not None
    step = db.insert_step(run_id, "model", "answer", {})
    db.insert_model_call(
        run_id, step["id"],
        provider="deepseek", model="deepseek-chat",
        request={"prompt": "x" * 70_000, "token": "sekrit", "tokens_in": 3},
        response={"text": "ok"},
        prompt_tokens=3, completion_tokens=1, latency_ms=12, status="succeeded",
        event_payload={"call_id": "call-big"},
    )
    detail = client.get(f"/runs/{run_id}/spans/model:call-big", headers=HEADERS)
    assert detail.status_code == 200
    body = detail.json()
    assert body["truncated"] is True
    assert body["bytes"] > 64 * 1024
    assert body["detail"]["request_json"]["tokens_in"] == 3
    assert body["detail"]["request_json"]["token"] == "<redacted>"

    other, _ = db.create_agent_run("org-1", "user-1", "tool", "tl-other", {"task_id": "z"})
    assert client.get(f"/runs/{other['id']}/spans/model:call-big", headers=HEADERS).status_code == 404
    assert client.get(f"/runs/{run_id}/spans/nope:1", headers=HEADERS).status_code == 404


def test_family_query_count_does_not_grow_with_children(make_db):
    db = _db(make_db, "timeline-queries")
    client = TestClient(create_app(db))
    chat, _ = db.create_agent_run("org-1", "user-1", "chat", "tl-count", {"message": "hi"})
    for index in range(2):
        db.create_agent_run(
            "org-1", "user-1", "tool", f"tl-count-{index}",
            {"task_id": f"t{index}"}, owner_run_id=chat["id"],
        )

    def count_get() -> int:
        seen = {"n": 0}

        def bump(*_args, **_kwargs):
            seen["n"] += 1

        event.listen(db.engine, "before_cursor_execute", bump)
        try:
            response = client.get(f"/runs/{chat['id']}/timeline", headers=HEADERS)
            assert response.status_code == 200
        finally:
            event.remove(db.engine, "before_cursor_execute", bump)
        return seen["n"]

    first = count_get()
    for index in range(2, 10):
        db.create_agent_run(
            "org-1", "user-1", "tool", f"tl-count-{index}",
            {"task_id": f"t{index}"}, owner_run_id=chat["id"],
        )
    second = count_get()
    assert first == second
    assert first > 0
