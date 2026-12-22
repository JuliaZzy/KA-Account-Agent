"""鉴权在计划通过之后、子任务之前。拒绝话术不经过作答模型。"""

from __future__ import annotations

import asyncio

from backend.llm import FakeLLM
from backend.orchestrator.auth_gate import NOT_FOUND_MSG, _Hit, choose_match, wrong_context_msg
from backend.orchestrator.gather import load_state
from backend.orchestrator.parent import execute_parent
from backend.orchestrator.plan import company_mentions_from, plan_schema
from backend.orchestrator.prompt import build_answer_prompt, plan_system
from backend.schemas import Partnership
from backend.service import handle_message, new_session
from backend.services.chat_run import work_chat


def test_plan_schema_asks_for_mentions_and_does_not_judge_them():
    required = plan_schema()["schema"]["required"]
    assert "company_mentions" in required
    assert "refers_to_current" in required
    assert "declined" in required
    system = plan_system()
    assert "company_mentions" in system
    assert "不判断" in system
    assert "附件为「（无）」时不要排这个任务" in system
    assert "都排这个，不排 contract_agent" in system
    assert "not_supported" in system
    answer = build_answer_prompt("truncated shown_rows")
    assert "没有材料就按用户的话短答" not in answer
    assert "材料里没有失败记录" in answer
    assert "不要自己写总行数" in answer
    assert company_mentions_from({"company_mentions": [" 家乐氏 ", "家乐氏", ""]}) == ["家乐氏"]
    assert company_mentions_from({"tasks": []}) == []


def test_choose_match_keeps_one_exact_name_and_refuses_a_tie():
    rows = [
        {"id": "a", "name": "家乐氏", "score": 0.4},
        {"id": "b", "name": "家乐士", "score": 0.99},
    ]
    assert choose_match("家乐氏", rows) == ("a", "家乐氏")
    tied = [
        {"id": "a", "name": "甲公司", "score": 0.80},
        {"id": "b", "name": "乙公司", "score": 0.74},
    ]
    assert choose_match("丙公司", tied) is _Hit.AMBIGUOUS
    assert choose_match("丙公司", [{"id": "a", "name": "甲公司", "score": 0.2}]) is _Hit.NONE


def _session(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    session = new_session(db, "ps-1", "u-a")
    db.update_session(session["id"], title="Hello", tags=[])
    return db.session(session["id"])


def _plan(mentions: list[str], *, tasks: bool = True) -> dict:
    body: dict = {"company_mentions": mentions, "refers_to_current": False}
    if tasks:
        body["tasks"] = [{
            "id": "d",
            "name": "data_agent",
            "title": "查询采购额",
            "input": {"question": "采购额"},
            "depends_on": [],
        }]
    else:
        body["tasks"] = []
    return body


def _run(db, message: str, plan: dict, text_reply: str = "模型不该写这句话"):
    session = _session(db)
    llm = FakeLLM(json_replies=[plan], text_reply=text_reply)
    run_id = next(iter(handle_message(db, llm, session["id"], message)))["run_id"]
    assert work_chat(db, llm, run_id) is True
    saved = db.find_agent_run("dist-1", run_id)
    return llm, saved, db.run_trace("dist-1", run_id)


def _phases(trace) -> list[str]:
    found = []
    for row in trace["checkpoints"]:
        state = load_state(row) or {}
        if isinstance(state.get("phase"), str):
            found.append(state["phase"])
    return found


def test_wrong_context_stops_before_a_child_and_names_the_other_brand(db):
    db.upsert_partnership(Partnership(
        id="ps-2", brand_id="brand-2", distributor_id="dist-1",
        brand_name="家乐氏", distributor_name="Dist", ship_to_country="US", currency="USD",
    ))
    llm, run, trace = _run(db, "查一下家乐氏的采购额", _plan(["家乐氏"]))
    reply = run["output_json"]["text"]
    assert reply == wrong_context_msg("家乐氏")
    assert run["status"] == "succeeded"
    assert db.find_runs_by_owner(run["id"]) == []
    assert not any(call["kind"] == "text" for call in llm.calls)
    assert "auth_blocked" in _phases(trace)
    state = load_state(trace["checkpoints"][-1])
    assert state["auth_outcome"] == "wrong_context"


def test_missing_and_unrelated_companies_get_the_same_reply(db):
    db.upsert_brand("brand-x", "隐秘品牌")
    _, hidden, hidden_trace = _run(db, "隐秘品牌上个月的采购额", _plan(["隐秘品牌"]))
    _, missing, missing_trace = _run(db, "火星公司上个月的采购额", _plan(["火星公司"]))
    assert hidden["output_json"]["text"] == missing["output_json"]["text"] == NOT_FOUND_MSG
    assert "隐秘" not in hidden["output_json"]["text"]
    assert "火星" not in missing["output_json"]["text"]
    hidden_state = load_state(hidden_trace["checkpoints"][-1])
    missing_state = load_state(missing_trace["checkpoints"][-1])
    assert hidden_state["auth_outcome"] == missing_state["auth_outcome"] == "denied"
    blob = str(hidden_trace["checkpoints"][-1]) + str(missing_trace["checkpoints"][-1])
    assert "no_relation" not in blob and "not_found" not in blob
    assert db.find_runs_by_owner(hidden["id"]) == []
    assert db.find_runs_by_owner(missing["id"]) == []


def test_an_unknown_name_hides_a_page_switch(db):
    db.upsert_partnership(Partnership(
        id="ps-2", brand_id="brand-2", distributor_id="dist-1",
        brand_name="家乐氏", distributor_name="Dist", ship_to_country="US", currency="USD",
    ))
    _, run, _trace = _run(db, "对比家乐氏和火星公司", _plan(["家乐氏", "火星公司"]))
    assert run["output_json"]["text"] == NOT_FOUND_MSG
    assert "家乐氏" not in run["output_json"]["text"]


def test_the_dictionary_catches_a_brand_the_planner_did_not_list(db):
    db.upsert_partnership(Partnership(
        id="ps-2", brand_id="brand-2", distributor_id="dist-1",
        brand_name="家乐氏", distributor_name="Dist", ship_to_country="US", currency="USD",
    ))
    _, run, _trace = _run(db, "家乐氏上个月的采购额是多少", _plan([]))
    assert run["output_json"]["text"] == wrong_context_msg("家乐氏")
    assert db.find_runs_by_owner(run["id"]) == []


def test_another_distributor_uses_the_same_denial_as_a_missing_company(db):
    db.upsert_distributor("dist-9", "联采贸易")
    _, run, trace = _run(db, "联采贸易的采购额", _plan(["联采贸易"]))
    assert run["output_json"]["text"] == NOT_FOUND_MSG
    assert "联采" not in run["output_json"]["text"]
    assert load_state(trace["checkpoints"][-1])["auth_outcome"] == "denied"


def test_the_chinese_alias_is_the_current_page_when_that_brand_is_open(db):
    db.upsert_brand("brand-1", "Red Bull")
    db.set_brand_aliases("brand-1", ["红牛"])
    llm, run, trace = _run(db, "红牛这份协议什么时候到期？", _plan(["红牛"], tasks=False), text_reply="2031-09-30 到期。")
    assert run["output_json"]["text"] == "2031-09-30 到期。"
    assert "auth_allowed" in _phases(trace)
    assert llm.calls


def test_the_chinese_alias_of_another_brand_asks_for_that_page(db):
    db.upsert_brand("brand-2", "Red Bull")
    db.set_brand_aliases("brand-2", ["红牛"])
    db.upsert_partnership(Partnership(
        id="ps-2", brand_id="brand-2", distributor_id="dist-1",
        brand_name="Red Bull", distributor_name="Dist", ship_to_country="US", currency="USD",
    ))
    _, run, _trace = _run(db, "红牛的各个SKU最小起订量是多少？", _plan(["红牛"]))
    assert run["output_json"]["text"] == wrong_context_msg("Red Bull")
    assert db.find_runs_by_owner(run["id"]) == []


def test_the_current_brand_is_allowed_through_to_the_answer(db):
    llm, run, trace = _run(db, "看看 Brand 的目录", _plan(["Brand"], tasks=False), text_reply="当前品牌可以查。")
    assert run["output_json"]["text"] == "当前品牌可以查。"
    assert "auth_allowed" in _phases(trace)
    assert "auth_blocked" not in _phases(trace)
    assert llm.calls
    assert db.find_runs_by_owner(run["id"]) == []


def test_a_blocked_checkpoint_is_replayed_without_calling_the_model(db):
    from datetime import timedelta

    from backend.db import utcnow
    from backend.orchestrator.gather import checkpoint_state

    session = _session(db)
    run, _created = db.create_agent_run("dist-1", "u-a", "chat", "auth-replay", {
        "session_id": session["id"], "message": "火星公司",
    })
    assert db.claim_chat_turn(run["id"], "worker", utcnow() + timedelta(minutes=5)) is not None
    db.append_checkpoint(run["id"], checkpoint_state([], [], [], extra={
        "phase": "auth_blocked", "auth_outcome": "denied", "auth_message": NOT_FOUND_MSG,
    }))
    llm = FakeLLM(text_reply="不该再问模型")
    fresh = db.find_agent_run("dist-1", run["id"])
    out = asyncio.run(execute_parent(db, llm, fresh, session))
    assert out["text"] == NOT_FOUND_MSG
    assert llm.calls == []
