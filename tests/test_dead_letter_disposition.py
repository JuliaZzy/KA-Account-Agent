"""死信权限、并发处置、原记录保留及副作用重放隔离。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.db import utcnow
from backend.db.outcome import Outcome


def failed(db, *, side_effect=False):
    db.upsert_user("u-a", "dist-1", "用户")
    run, _ = db.create_agent_run("dist-1", "u-a", "tool", "dead-letter-source", {"task_id": "mail"})
    db.claim_chat_turn(run["id"], "worker", utcnow() + timedelta(minutes=5))
    call = None
    if side_effect:
        step = db.insert_step(run["id"], "tool", "邮件", {})
        call, created = db.claim_tool_call(run["id"], step["id"], tool_name="send_email",
            args={"to": "buyer@example.com", "body": "报价"}, idempotency_key="business-mail-key")
        assert created
    db.finalize_run_row(run["id"], Outcome(kind="failed", reason="test", dead_letter=True,
        error={"code": "UNKNOWN", "kind": "unknown", "message": "原错误", "request_id": "original"}), lease_owner="worker")
    return run["id"], db.list_dead_letter_jobs(run["id"])[0], call


@pytest.mark.parametrize("action", ["handled", "discarded", "review"])
def test_http_disposition_is_scoped_and_audited(db, action):
    run_id, job, _ = failed(db)
    client = TestClient(create_app(db))
    assert client.post(f"/api/dead-letters/{job['id']}/dispose", json={"action": action, "note": "已核对"}).status_code == 422
    headers = {"X-User-Id": "u-a"}
    result = client.post(f"/api/dead-letters/{job['id']}/dispose", headers=headers, json={"action": action, "note": "已核对"})
    assert result.status_code == 200
    assert result.json()["disposition"] == action
    assert result.json()["error_json"] == job["error_json"]
    assert db.find_agent_run_by_id(run_id)["status"] == "failed"
    assert db.dead_letter_queue("another-org") == []
    assert db.dispose_dead_letter("another-org", "u-a", job["id"], "handled", "不允许") is None
    assert db.run_trace("dist-1", run_id)["audit_logs"][-1]["action"] == "dead_letter.disposed"


def test_two_replays_create_one_fresh_run_and_one_outbox(db):
    run_id, job, _ = failed(db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: db.dispose_dead_letter("dist-1", "u-a", job["id"], "replayed", "重放"), range(2)))
    assert results[0]["replay_run_id"] == results[1]["replay_run_id"]
    replay = db.find_agent_run_by_id(results[0]["replay_run_id"])
    assert replay["status"] == "queued" and replay["parent_run_id"] == run_id
    assert replay["replay_source_run_id"] == run_id
    assert replay["deadline_at"] > utcnow()
    assert replay["execution_failures"] == replay["infrastructure_attempts"] == 0
    assert len(db.run_trace("dist-1", replay["id"])["outbox"]) == 1
    with pytest.raises(ValueError):
        db.dispose_dead_letter("dist-1", "u-a", job["id"], "discarded", "不能覆盖")


@pytest.mark.parametrize("changed", [False, True])
def test_replay_reuses_original_side_effect_key_or_requires_review(db, changed):
    _, job, original = failed(db, side_effect=True)
    result = db.dispose_dead_letter("dist-1", "u-a", job["id"], "replayed", "恢复")
    replay_id = result["replay_run_id"]
    db.claim_chat_turn(replay_id, "replay-worker", utcnow() + timedelta(minutes=5))
    step = db.insert_step(replay_id, "tool", "恢复邮件", {})
    args = {"to": "other@example.com" if changed else "buyer@example.com", "body": "报价"}
    row, created = db.claim_tool_call(replay_id, step["id"], tool_name="send_email", args=args,
                                     idempotency_key="new-planner-task-number")
    assert not created
    if changed:
        assert row["status"] == "response_lost" and row["error_json"]["manual_review"]
    else:
        assert row["id"] == original["id"]
        assert row["idempotency_key"] == "business-mail-key"


def test_recovery_monitor_includes_pending_and_resolved_dead_letters(db):
    _, job, _ = failed(db)
    assert db.recovery_facts("dist-1")["dead_letters_pending"] == 1
    db.dispose_dead_letter("dist-1", "u-a", job["id"], "review", "核查")
    assert db.recovery_facts("dist-1")["dead_letters_pending"] == 1
    db.dispose_dead_letter("dist-1", "u-a", job["id"], "handled", "完成")
    assert db.recovery_facts("dist-1")["dead_letters_pending"] == 0
