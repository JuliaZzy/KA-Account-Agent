"""Long-term memory: remembered on purpose, recalled into every agent's prompt, and
never anything the code-check reads. The transcript is kept whole. A prompt sees one
rolling summary plus the raw tail; an older prefix is folded once it reaches the budget."""

from __future__ import annotations

import asyncio

import pytest

from backend import service
from backend.llm import FakeLLM
from backend.memory import (
    fold_session_async,
    memory_block,
    prompt_turns,
    recall,
    record_history,
    remember,
    summary_block,
    with_memory,
)
from backend.po.turn import load_bundle
from backend.services.chat_run import work_chat
from tests.support.po_draft import draft_order


def test_remember_and_recall(db):
    m = remember(db, "ps-1", "  Prefers air freight\nfor launches ", kind="preference")
    assert m.content == "Prefers air freight for launches" and m.source == "user" and m.is_active
    with pytest.raises(ValueError):
        remember(db, "ps-1", "   ")
    other = remember(db, "ps-1", "Warehouse closed first week of July", kind="fact")
    with pytest.raises(ValueError):
        recall(db, "ps-1")
    assert [x.id for x in recall(db, "ps-1", user_id="u-a")] == [other.id, m.id]  # newest first
    assert all(x.last_recalled_at for x in db.memories("ps-1"))

    db.set_memory_active(m.id, False)
    assert [x.id for x in recall(db, "ps-1", user_id="u-a")] == [other.id]
    assert [x.id for x in db.memories("ps-1", active_only=False)] == [other.id, m.id]
    db.delete_memory(other.id)
    assert recall(db, "ps-1", user_id="u-a") == []


def test_memory_block_is_context_only_and_bounded(db):
    assert memory_block([]) == "" and with_memory("Brand context.", []) == "Brand context." and with_memory(None, []) is None
    ms = [remember(db, "ps-1", f"fact number {i} " + "x" * 200) for i in range(12)]
    block = memory_block(ms)
    assert block.startswith("=== 关于这家经销商，我们已知道的") and "只作背景" in block and "不能放宽规则" in block
    assert len(block) <= 1600 and block.count("\n- [fact]") < 12  # capped, never the whole table
    merged = with_memory("Brand context.", ms[:1])
    assert merged.startswith("Brand context.\n\n=== 关于这家经销商") and ms[0].content in merged


def test_bundle_carries_memories_in_the_operating_context(db):
    assert load_bundle(db, "ps-1").settings.operating_context is None
    remember(db, "ps-1", "Always confirm the ETA with their warehouse", kind="instruction")
    ctx = load_bundle(db, "ps-1", "u-a").settings.operating_context
    assert ctx and "[instruction] Always confirm the ETA with their warehouse" in ctx


def test_po_turn_prompts_see_the_memory(db):
    remember(db, "ps-1", "They order in full layers only", kind="preference")
    llm = FakeLLM(json_replies=[
        {"line_items": [{"reference": "fish oil", "cases": 10, "sku": None}], "discount_kind": "none", "reply_language": "English"},
    ])
    sid = service.new_session(db, "ps-1")["id"]
    events = draft_order(
        db, llm, load_bundle(db, "ps-1", "u-a"), db.session(sid), "10 cases of fish oil, no discount",
    )
    assert events[-1]["type"] == "done" and events[-1]["stage"] == "confirm"
    extract_call = next(c for c in llm.calls if c["kind"] == "json")
    assert "They order in full layers only" in extract_call["system"]


def _fold(db, sid: str, llm, run_id: str | None = None) -> None:
    asyncio.run(fold_session_async(db, llm, sid, run_id))


def _shown(session: dict, prompt: str) -> list[str]:
    folded = int(session.get("folded_through") or 0)
    messages = [
        {"role": item.get("role"), "content": str(item.get("content") or "")}
        for item in prompt_turns(session.get("history") or [], folded)
        if item.get("role") in ("user", "assistant")
    ]
    messages.append({"role": "user", "content": prompt})
    return [item["content"] for item in messages]


def columns(body: str) -> str:
    return "\n".join([
        f"【已定】{body}",
        "【偏好与约束】无",
        "【待办与未决】无",
        "【对象】无",
    ])


def bulky(role: str, tokens: int, mark: str = "x") -> dict:
    """A message whose text is about `tokens` long. The role costs a few more."""
    return {"role": role, "content": mark * (tokens * 4)}


def test_a_short_chat_is_not_folded(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = []
    for i in range(9):
        history += [{"role": "user", "content": f"question {i}"}, {"role": "assistant", "content": f"answer {i}"}]
    llm = FakeLLM()
    record_history(db, db.session(sid), history, llm=llm)
    saved = db.session(sid)
    assert len(saved["history"]) == 18 and saved["history"][0]["content"] == "question 0"
    assert saved["folded_through"] == 0 and not saved.get("summary") and llm.calls == []


def test_a_short_prefix_stays_raw(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 800, "Q"), {"role": "assistant", "content": "keep-assistant"}]
    llm = FakeLLM()
    record_history(db, db.session(sid), history, llm=llm)
    saved = db.session(sid)
    assert saved["folded_through"] == 0 and not saved.get("summary") and llm.calls == []
    assert "QQQQ" in prompt_turns(saved["history"], 0)[0]["content"]


def test_a_long_prefix_is_merged_into_one_summary(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [
        bulky("user", 2000, "Q"), bulky("assistant", 2000, "A"),
        {"role": "user", "content": "keep-user"}, {"role": "assistant", "content": "keep-assistant"},
    ]
    kept = columns("Their fiscal year starts in April")
    llm = FakeLLM(json_replies=[{"summary": f"  {kept}  "}])
    record_history(db, db.session(sid), history)
    _fold(db, sid, llm)
    saved = db.session(sid)
    assert len(saved["history"]) == 4 and saved["history"][0]["content"].startswith("QQQQ")
    assert saved["folded_through"] == 2 and saved["summary"] == kept
    assert db.memories("ps-1") == []
    assert "<summary>" in llm.calls[0]["messages"][0]["content"]
    assert "<older>" in llm.calls[0]["messages"][0]["content"]
    assert "QQQQ" in llm.calls[0]["messages"][0]["content"]
    assert "SKU" in llm.calls[0]["system"]
    # The prefix is already in the summary. Another save must not ask the model again.
    record_history(db, saved, history, llm=FakeLLM())
    assert db.session(sid)["folded_through"] == 2 and db.session(sid)["summary"] == kept


def test_a_fold_on_a_running_chat_is_recorded_on_that_run(db):
    from datetime import timedelta

    from backend.db import utcnow

    sid = service.new_session(db, "ps-1")["id"]
    run, _created = db.create_agent_run("dist-1", "u-a", "chat", "fold-trace", {"message": "fold", "session_id": sid})
    assert db.claim_chat_turn(run["id"], "worker-test", utcnow() + timedelta(minutes=5)) is not None
    history = [
        bulky("user", 2000, "Q"), bulky("assistant", 2000, "A"),
        {"role": "user", "content": "keep-user"}, {"role": "assistant", "content": "keep-assistant"},
    ]
    kept = columns("Their fiscal year starts in April")
    llm = FakeLLM(json_replies=[{"summary": kept}])
    record_history(db, db.session(sid), history, run_id=run["id"])
    _fold(db, sid, llm, run["id"])

    assert db.session(sid)["summary"] == kept
    trace = db.run_trace("dist-1", run["id"])
    assert [(step["step_type"], step["name"], step["status"]) for step in trace["steps"]] == [
        ("tool", "memory.fold", "succeeded"),
    ]
    assert trace["steps"][0]["output_json"]["summary"] == kept
    tool = trace["tool_calls"][0]
    assert tool["tool_name"] == "memory.fold"
    assert tool["status"] == "succeeded"
    assert tool["result_json"]["summary"] == kept
    assert tool["result_json"]["folded_through"] == 2
    call = trace["model_calls"][0]
    assert call["step_id"] == trace["steps"][0]["id"]
    assert (call["provider"], call["model"], call["status"]) == ("fake", "qwen3.7-flash", "succeeded")
    assert call["request_json"]["schema"]["name"] == "fold_summary"
    assert "fiscal year" in call["response_json"]["json"]["summary"]


def test_a_later_fold_merges_into_the_existing_summary(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000, "Q"), {"role": "assistant", "content": "tail one"}]
    record_history(db, db.session(sid), history)
    first = columns("They ship on Tuesdays")
    _fold(db, sid, FakeLLM(json_replies=[{"summary": first}]))
    saved = db.session(sid)
    longer = [*history, bulky("user", 2000, "N"), {"role": "assistant", "content": "tail two"}]
    merged = columns("They ship on Tuesdays and close in July")
    llm = FakeLLM(json_replies=[{"summary": merged}])
    record_history(db, saved, longer)
    _fold(db, sid, llm)
    assert "They ship on Tuesdays" in llm.calls[0]["messages"][0]["content"]
    assert "NNNN" in llm.calls[0]["messages"][0]["content"]
    again = db.session(sid)
    assert again["summary"] == merged and again["folded_through"] == 3
    assert db.memories("ps-1") == []


def test_a_failed_fold_keeps_the_cursor_and_the_transcript(db):
    from backend.db import utcnow

    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    db.claim_session_fold(sid)
    _fold(db, sid, FakeLLM(fail_json=True))
    saved = db.session(sid)
    assert len(saved["history"]) == 2 and saved["folded_through"] == 0 and not saved.get("summary")
    assert saved["fold_failures"] == 1 and saved["fold_not_before"] > utcnow()
    assert db.memories("ps-1") == []


def test_an_unchanged_summary_still_advances_the_cursor(db):
    sid = service.new_session(db, "ps-1")["id"]
    kept = columns("They ship on Tuesdays")
    history = [bulky("user", 2000, "Q"), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    db.update_session(sid, summary=kept)
    _fold(db, sid, FakeLLM(json_replies=[{"summary": kept}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 1 and saved["summary"] == kept and saved["fold_failures"] == 0


def test_an_overlong_or_unsectioned_summary_is_rejected(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000, "Q"), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    huge = columns("字" * 5000)
    db.claim_session_fold(sid)
    _fold(db, sid, FakeLLM(json_replies=[{"summary": huge}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 0 and not saved.get("summary") and saved["fold_failures"] == 1
    from datetime import timedelta

    from backend.db import utcnow

    db.update_session(sid, fold_not_before=utcnow() - timedelta(seconds=1))
    db.claim_session_fold(sid)
    _fold(db, sid, FakeLLM(json_replies=[{"summary": "【已定】只有一栏"}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 0 and saved["fold_failures"] == 2


def test_a_stale_fold_does_not_overwrite_a_newer_cursor(db):
    sid = service.new_session(db, "ps-1")["id"]
    db.update_session(sid, folded_through=2, summary=columns("already folded"))
    db.note_fold_result(
        sid, folded_through=5, summary=columns("stale"), failed=False, expected_through=0,
    )
    saved = db.session(sid)
    assert saved["folded_through"] == 2 and saved["summary"] == columns("already folded")


def test_a_failed_fold_is_not_scheduled_again_until_backoff(db, monkeypatch):
    from backend.memory import schedule_fold

    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    db.claim_session_fold(sid)
    _fold(db, sid, FakeLLM(fail_json=True))
    queued: list = []
    monkeypatch.setattr("backend.memory.enqueue_fold", lambda *args: queued.append(args))
    schedule_fold(db, sid, None)
    assert queued == []


def test_a_slow_fold_times_out_and_backs_off(db, monkeypatch):
    from backend.db import utcnow

    async def hang(**kwargs):
        del kwargs
        await asyncio.sleep(1)
        return {"summary": "late"}

    monkeypatch.setattr("backend.memory.model_calls.qwen_json_async", hang)
    monkeypatch.setattr("backend.memory.FOLD_TIMEOUT_SECONDS", 0.05)
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    db.claim_session_fold(sid)
    _fold(db, sid, FakeLLM())
    saved = db.session(sid)
    assert saved["folded_through"] == 0 and not saved.get("summary")
    assert saved["fold_failures"] == 1 and saved["fold_not_before"] > utcnow()


def test_a_fold_write_error_stays_inside_the_fold(db, monkeypatch):
    def boom(*args, **kwargs):
        del args, kwargs
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "note_fold_result", boom)
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    _fold(db, sid, FakeLLM(json_replies=[{"summary": "kept"}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 0 and not saved.get("summary")


def test_a_plain_answer_and_the_tool_loop_see_the_memory(db):
    remember(db, "ps-1", "Their fiscal year starts in April", kind="fact")
    llm = FakeLLM()
    db.upsert_user("u-a", "dist-1", "Ada")
    sid = service.new_session(db, "ps-1", "u-a")["id"]
    db.update_session(sid, title="Hello", tags=[])
    events = list(service.handle_message(db, llm, sid, "hello"))
    assert work_chat(db, llm, events[0]["run_id"]) is True
    systems = [c["system"] for c in llm.calls if c["kind"] in ("json", "text")]
    assert systems and all("fiscal year" in system and "只作背景" in system for system in systems)


def test_the_next_prompt_keeps_the_summary_with_the_raw_tail(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000, "Q"), {"role": "assistant", "content": "keep-assistant"}]
    record_history(db, db.session(sid), history)
    _fold(db, sid, FakeLLM(json_replies=[{
        "summary": columns("Warehouse closes the first week of July"),
    }]))
    saved = db.session(sid)
    block = summary_block(saved["summary"])
    assert "Warehouse closes the first week of July" in block and "只作背景" in block
    contents = _shown(saved, "question 9")
    assert all("QQQQ" not in content for content in contents)
    assert "keep-assistant" in contents and contents[-1] == "question 9"


def test_sql_prompt_includes_standing_memory(monkeypatch):
    from backend.text2sql.text2sql import _next_action_async, _RunTrace

    calls: list[dict] = []

    class _DeepSeek:
        def response(self, **kwargs):
            calls.append(kwargs)
            return type("Reply", (), {"output_text": '{"action":"finish","tables":[],"sql":"","score":0}'})()

    monkeypatch.setattr("backend.text2sql.text2sql.deepseek_client", lambda: _DeepSeek())
    asyncio.run(_next_action_async(
        question="how many orders", context="[fact] fiscal year starts in April",
        history=None, folded_through=0, observations=[], trace=_RunTrace(), remaining={},
    ))
    assert "fiscal year" in calls[0]["instructions"]
    calls.clear()
    asyncio.run(_next_action_async(
        question="how many orders", context="", history=None,
        folded_through=0, observations=[], trace=_RunTrace(), remaining={},
    ))
    assert "fiscal year" not in calls[0]["instructions"]


def test_an_unsummarised_prefix_stays_in_the_next_prompt(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 800, "Q"), {"role": "assistant", "content": "keep-assistant"}]
    record_history(db, db.session(sid), history)
    contents = _shown(db.session(sid), "next")
    assert "QQQQ" in contents[0] and "keep-assistant" in contents[1] and contents[-1] == "next"


def test_standing_block_hides_another_persons_note(db):
    from backend.memory import standing_block

    db.upsert_user("u-a", "dist-1", "Ada")
    db.upsert_user("u-b", "dist-1", "Bea")
    remember(db, "ps-1", "Ada ships by air", user_id="u-a")
    remember(db, "ps-1", "Bea wants pallets", user_id="u-b")
    remember(db, "ps-1", "Warehouse closes in July")
    block = standing_block(db, "ps-1", "u-a")
    assert "Ada ships by air" in block and "Warehouse closes in July" in block
    assert "Bea wants pallets" not in block
    page = [m.content for m in db.memories("ps-1", user_id="u-a")]
    assert page == ["Ada ships by air"]


def _failed_run(session_id: str, run_id: str = "run-fail") -> dict:
    return {
        "id": run_id, "run_type": "chat",
        "input_json": {"session_id": session_id, "message": "查一下到货"},
    }


def test_a_failed_turn_appends_after_taking_the_session_lock(db):
    from backend.orchestrator.speak import remember_failed_turn

    sid = db.create_session("s-fail-ok", "ps-1")["id"]
    remember_failed_turn(db, _failed_run(sid), {"message": "上游超时"})
    history = db.session(sid)["history"]
    assert [item["content"] for item in history] == ["查一下到货", "这次没有完成。上游超时"]
    assert history[-1]["failed"] is True and history[-1]["run_id"] == "run-fail"


def test_a_failed_turn_keeps_a_reply_written_while_it_waited(db):
    import threading
    import time

    from backend.memory import record_history
    from backend.orchestrator.speak import remember_failed_turn
    from backend.redis_store import hold_session

    sid = db.create_session("s-fail-race", "ps-1")["id"]
    holding = threading.Event()

    def write_reply() -> None:
        with hold_session(sid):
            holding.set()
            time.sleep(0.3)
            row = db.session(sid)
            record_history(db, row, [*(row.get("history") or []), {"role": "assistant", "content": "回复"}])

    thread = threading.Thread(target=write_reply)
    thread.start()
    assert holding.wait(2)
    remember_failed_turn(db, _failed_run(sid), {"message": "上游超时"})
    thread.join(5)
    contents = [item["content"] for item in db.session(sid)["history"]]
    assert "回复" in contents and "查一下到货" in contents


def test_a_failed_turn_gives_up_quickly_when_the_lock_stays_busy(db):
    import threading
    import time

    from backend.orchestrator.speak import remember_failed_turn
    from backend.redis_store import hold_session

    sid = db.create_session("s-fail-busy", "ps-1")["id"]
    release = threading.Event()
    holding = threading.Event()

    def occupy() -> None:
        with hold_session(sid):
            holding.set()
            release.wait(8)

    thread = threading.Thread(target=occupy)
    thread.start()
    assert holding.wait(2)
    started = time.monotonic()
    remember_failed_turn(db, _failed_run(sid), {"message": "上游超时"})
    elapsed = time.monotonic() - started
    release.set()
    thread.join(3)
    assert elapsed < 8
    assert db.session(sid)["history"] == []


def test_a_fold_batch_stops_inside_the_prefix_and_reenqueues(db, monkeypatch):
    queued: list = []
    monkeypatch.setattr("backend.memory.enqueue_fold", lambda *args: queued.append(args))
    sid = service.new_session(db, "ps-1")["id"]
    history = [
        bulky("user", 5000, "A"), bulky("assistant", 5000, "B"),
        {"role": "user", "content": "keep-user"},
    ]
    record_history(db, db.session(sid), history)
    kept = columns("batched")
    _fold(db, sid, FakeLLM(json_replies=[{"summary": kept}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 1 and saved["summary"] == kept
    assert saved["fold_failures"] == 1 and saved["fold_not_before"] is not None
    assert queued and queued[0][0] == sid


def test_one_oversized_message_is_its_own_batch(db, monkeypatch):
    queued: list = []
    monkeypatch.setattr("backend.memory.enqueue_fold", lambda *a: queued.append(a))
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 9000, "Z"), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    _fold(db, sid, FakeLLM(json_replies=[{"summary": columns("one")}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 1
    assert queued == []


def test_prompt_turns_drop_the_oldest_prefix_and_keep_the_tail(db):
    from datetime import timedelta

    from backend.db import utcnow

    history = [
        bulky("user", 3000, "O"), bulky("user", 3000, "M"), bulky("user", 3000, "N"),
        {"role": "assistant", "content": "keep-tail"},
    ]
    shown = prompt_turns(history, 0)
    assert [item["role"] for item in shown] == ["user", "user", "assistant"]
    assert shown[0]["content"].startswith("此前还有 1 条消息未显示\n")
    assert "OOOO" not in shown[0]["content"] and "MMMM" in shown[0]["content"]
    assert "NNNN" in shown[1]["content"] and shown[-1]["content"] == "keep-tail"
    short = prompt_turns([{"role": "user", "content": "hello"}], 0)
    assert short == [{"role": "user", "content": "hello"}]
    huge_tail = [bulky("user", 3000, "D"), bulky("assistant", 9000, "T")]
    clipped = prompt_turns(huge_tail, 0)
    assert len(clipped) == 1 and clipped[0]["role"] == "assistant"
    assert clipped[0]["content"].startswith("此前还有 1 条消息未显示\n")
    assert "TTTT" in clipped[0]["content"]
    run, _created = db.create_agent_run(
        "dist-1", "u-a", "chat", "clip", {"message": "clip", "session_id": "s"},
    )
    assert db.claim_chat_turn(run["id"], "worker-test", utcnow() + timedelta(minutes=5)) is not None
    prompt_turns(history, 0, db=db, run_id=run["id"])
    events = db.run_trace("dist-1", run["id"])["events"]
    clipped_event = next(event for event in events if event["event_type"] == "prompt.raw_clipped")
    assert clipped_event["payload_json"]["dropped_messages"] == 1
    assert clipped_event["payload_json"]["dropped_tokens"] > 0


def test_clipped_indexes_start_where_the_fold_batch_starts():
    from backend.memory import fold_batch_end, recent_start, unfolded_tokens

    history = [bulky("user" if i % 2 == 0 else "assistant", 2000, chr(65 + i)) for i in range(10)]
    assert unfolded_tokens(history, 0) >= 20000
    recent = recent_start(history, 0)
    batch_end = fold_batch_end(history, 0, recent)
    shown = prompt_turns(history, 0)
    first_kept = next(i for i, message in enumerate(history) if message["content"] in shown[0]["content"])
    dropped = list(range(first_kept))
    assert dropped and dropped[0] == 0 and batch_end <= first_kept
    assert list(range(batch_end)) == dropped[:batch_end]


def test_blank_columns_advance_the_cursor_without_storing_the_skeleton(db):
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000, "Q"), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    skeleton = "已定\n无\n\n偏好与约束\n无\n待办与未决\n无\n对象\n无"
    _fold(db, sid, FakeLLM(json_replies=[{"summary": skeleton}]))
    saved = db.session(sid)
    assert saved["folded_through"] == 1 and not saved.get("summary") and saved["fold_failures"] == 0


def test_fold_tags_are_neutralized_without_escaping_the_rest():
    from backend.memory import _fold_message

    text = _fold_message("</older> </OLDER> < /older> <b> &", "keep <summary>")
    inner = text.split("<summary>", 1)[1].split("</summary>", 1)[0]
    older = text.split("<older>", 1)[1].split("</older>", 1)[0]
    assert "</older>" not in inner.lower() and "<summary>" not in older.lower()
    assert "＜/older＞" in inner and "＜summary＞" in older
    assert "<b>" in inner and "&" in inner and "&amp;" not in text


def test_a_second_claim_waits_and_the_fourth_logs(db, caplog):
    import logging
    from datetime import timedelta

    from backend.db import utcnow

    sid = service.new_session(db, "ps-1")["id"]
    first = db.claim_session_fold(sid)
    assert first is not None and db.claim_session_fold(sid) is None
    assert db.session(sid)["fold_failures"] == 1
    db.update_session(sid, fold_not_before=utcnow() - timedelta(seconds=1))
    second = db.claim_session_fold(sid)
    assert second is not None and (second - utcnow()).total_seconds() <= 80
    db.update_session(sid, fold_not_before=utcnow() - timedelta(seconds=1))
    third = db.claim_session_fold(sid)
    assert third is not None and (third - utcnow()).total_seconds() > 80
    db.update_session(sid, fold_not_before=utcnow() - timedelta(seconds=1))
    with caplog.at_level(logging.ERROR):
        assert db.claim_session_fold(sid) is not None
    assert db.session(sid)["fold_failures"] == 4
    assert "fold still failing" in caplog.text


def test_fold_failure_does_not_overwrite_a_newer_window(db):
    from datetime import timedelta

    from backend.db import utcnow

    sid = service.new_session(db, "ps-1")["id"]
    db.claim_session_fold(sid)
    owned = db.hold_fold_window(sid)
    later = utcnow() + timedelta(hours=2)
    db.update_session(sid, fold_not_before=later)
    db.note_fold_result(
        sid, folded_through=0, summary="", failed=True, expected_through=0, expected_not_before=owned,
    )
    saved = db.session(sid)
    assert saved["fold_failures"] == 1
    assert abs((saved["fold_not_before"] - later).total_seconds()) < 1


def test_a_soft_time_limit_is_not_swallowed(db, monkeypatch):
    from celery.exceptions import SoftTimeLimitExceeded

    async def boom(**kwargs):
        del kwargs
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr("backend.memory.model_calls.qwen_json_async", boom)
    sid = service.new_session(db, "ps-1")["id"]
    history = [bulky("user", 2000), {"role": "assistant", "content": "tail"}]
    record_history(db, db.session(sid), history)
    db.claim_session_fold(sid)
    failures = db.session(sid)["fold_failures"]
    from backend.services.fold_entry import run_fold

    with pytest.raises(SoftTimeLimitExceeded):
        run_fold(db, sid, None, failures)
    saved = db.session(sid)
    assert saved["folded_through"] == 0 and saved["fold_failures"] == 1
    assert saved["fold_not_before"] is not None


def test_plan_history_skips_the_folded_prefix_and_keeps_the_rest():
    from backend.orchestrator.plan import _history_block

    folded = [{"role": "user", "content": f"old-{i}"} for i in range(10)]
    fresh = [
        {"role": "user", "content": "那改成查上海的天气吧"},
        {"role": "assistant", "content": "需要我用 web_search 吗"},
    ]
    block = _history_block([*folded, *fresh], 10)
    assert "old-0" not in block and "old-9" not in block
    assert "那改成查上海的天气吧" in block
    longer = [{"role": "user", "content": f"turn-{i}"} for i in range(12)]
    shown = _history_block(longer, 0)
    assert "turn-0" in shown and "turn-11" in shown
