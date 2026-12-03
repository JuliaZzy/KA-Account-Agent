"""临时标题与独立并发的 OPEN 精修，不阻塞聊天，不覆盖用户改名。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text

from backend.db import utcnow
from backend.llm import FakeLLM
from backend.service import new_session
from backend.services.chat_run import enqueue_chat_run, execute_chat, work_chat
from backend.services.run_worker import work_once
from backend.services.session_title import (
    mark_provisional,
    provisional_title,
    read_provisional,
    schedule_title_refine,
    title_capacity_busy,
)


def test_provisional_title_prefers_message_then_attachment():
    assert provisional_title("  hello   world  ", []) == "hello world"
    assert provisional_title("", ["agreement.pdf"]) == "agreement.pdf"
    assert provisional_title("", []) == "New chat"


def test_user_edited_title_skips_open_refine(db):
    llm = FakeLLM(json_replies=[{"tags": ["po"], "title": "model title"}], text_reply="ok")
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    run = enqueue_chat_run(db, session, "first line for the list")
    assert db.session(session["id"])["title"] == "first line for the list"
    assert read_provisional(session["id"]) == "first line for the list"
    db.update_session(session["id"], title="I renamed this")
    assert work_chat(db, llm, run["id"]) is True
    assert [row for row in db.find_runs_by_owner(run["id"]) if row["run_type"] == "open"] == []
    assert db.session(session["id"])["title"] == "I renamed this"
    assert read_provisional(session["id"]) is None


def test_title_capacity_busy_uses_running_chat_count(db, monkeypatch):
    monkeypatch.setattr(
        "backend.services.session_title.limits",
        lambda: type("L", (), {"global_running": 10})(),
    )
    monkeypatch.setattr(db, "count_running_chat_parents", lambda: 8)
    assert title_capacity_busy(db) is True
    monkeypatch.setattr(db, "count_running_chat_parents", lambda: 7)
    assert title_capacity_busy(db) is False


def test_schedule_title_is_idempotent_per_session(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    run = enqueue_chat_run(db, session, "hello")
    mark_provisional(session["id"], "hello")
    finished = {
        **db.find_agent_run_by_id(run["id"]),
        "status": "succeeded",
    }
    first = schedule_title_refine(db, finished)
    second = schedule_title_refine(db, finished)
    assert first is not None and second is not None
    assert first["id"] == second["id"]
    assert first["owner_run_id"] is None
    assert first["parent_run_id"] == run["id"]


def test_title_finishes_while_chat_is_still_running(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    chat = enqueue_chat_run(db, session, "首条消息")
    title = next(row for row in db.find_runs_by_parent(chat["id"]) if row["run_type"] == "open")
    assert db.claim_chat_turn(chat["id"], "chat-worker", utcnow() + timedelta(minutes=5))
    llm = FakeLLM(json_replies=[{"tags": ["po"], "title": "提前生成的标题"}])

    assert work_once(db, "title-worker", execute_chat(db, llm), run_id=title["id"], take_run_gate=False)
    assert db.find_agent_run_by_id(chat["id"])["status"] == "running"
    assert db.find_agent_run_by_id(title["id"])["status"] == "succeeded"
    assert db.session(session["id"])["title"] == "提前生成的标题"
    assert (title["deadline_at"] - title["created_at"]).total_seconds() == 120
    assert db.run_trace("dist-1", chat["id"])["model_calls"] == []


def test_second_message_with_old_session_snapshot_keeps_first_title_task(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    first = enqueue_chat_run(db, session, "首条消息")
    opened = next(row for row in db.find_runs_by_parent(first["id"]) if row["run_type"] == "open")
    second = enqueue_chat_run(db, session, "后续消息")
    assert db.session(session["id"])["title"] == "首条消息"
    assert db.find_agent_run_by_idempotency("dist-1", f"title:{session['id']}")["id"] == opened["id"]
    assert db.find_runs_by_parent(second["id"]) == []
    assert opened["input_json"]["message"] == "首条消息"


@pytest.mark.parametrize("failure", ["model", "deadline"])
def test_title_failure_does_not_fail_chat(db, failure):
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    chat = enqueue_chat_run(db, session, "首条消息")
    title = next(row for row in db.find_runs_by_parent(chat["id"]) if row["run_type"] == "open")
    if failure == "deadline":
        with db.engine.begin() as connection:
            connection.execute(text("UPDATE agent_runs SET deadline_at=:deadline WHERE id=:id"),
                               {"id": title["id"], "deadline": utcnow() - timedelta(seconds=1)})
    assert work_once(db, "title-worker", execute_chat(db, FakeLLM(fail_json=True)),
                     run_id=title["id"], take_run_gate=False)
    ended = db.find_agent_run_by_id(title["id"])
    if failure == "deadline":
        assert ended["status"] == "failed"
        assert ended["error_json"]["code"] == "COST_BUDGET_EXCEEDED"
    else:
        assert ended["output_json"]["ok"] is False
        assert db.run_trace("dist-1", title["id"])["model_calls"][0]["status"] == "failed"
    assert db.find_agent_run_by_id(chat["id"])["status"] == "queued"
    assert db.session(session["id"])["title"] == "首条消息"
    assert work_chat(db, FakeLLM(text_reply="正常回复"), chat["id"])
    assert db.find_agent_run_by_id(chat["id"])["status"] == "succeeded"


def test_user_renames_while_title_model_runs(db, monkeypatch):
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    chat = enqueue_chat_run(db, session, "首条消息")
    title = next(row for row in db.find_runs_by_parent(chat["id"]) if row["run_type"] == "open")
    llm = FakeLLM(json_replies=[{"tags": [], "title": "模型标题"}])
    complete = llm.complete_json

    def rename_and_complete(**kwargs):
        db.update_session(session["id"], title="用户手动标题")
        return complete(**kwargs)

    monkeypatch.setattr(llm, "complete_json", rename_and_complete)
    assert work_once(db, "title-worker", execute_chat(db, llm), run_id=title["id"], take_run_gate=False)
    assert db.session(session["id"])["title"] == "用户手动标题"
    assert db.find_agent_run_by_id(title["id"])["output_json"]["skipped"] == "user_title"


@pytest.mark.parametrize("failure", ["create", "dispatch"])
def test_title_enqueue_failure_does_not_reject_chat_and_can_be_repaired(db, monkeypatch, failure):
    from backend.services import session_title

    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")

    def fail(*_args, **_kwargs):
        raise RuntimeError("注入标题入队失败")

    with monkeypatch.context() as patch:
        if failure == "create":
            patch.setattr(session_title, "create_agent_run", fail)
        else:
            patch.setattr("backend.services.dispatcher.dispatch_pending", fail)
        chat = enqueue_chat_run(db, session, "首条消息")
    assert db.find_agent_run_by_id(chat["id"])["status"] == "queued"
    assert work_chat(db, FakeLLM(text_reply="正常回复"), chat["id"])
    titles = [row for row in db.find_runs_by_parent(chat["id"]) if row["run_type"] == "open"]
    assert len(titles) == 1
    assert titles[0]["status"] == "succeeded"
