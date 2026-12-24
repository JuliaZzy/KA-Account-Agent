"""确认闸门：令牌、订单和会话同一次提交；哈希在点击时重算；双击只有一张订单。"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from backend.llm import FakeLLM
from backend.po.turn import confirm_order, load_bundle
from backend.schemas import AgentSettings, CommercialRule, PurchaseOrder
from tests.support.po_draft import draft_order

ORDER_MESSAGE = "10 cases of fish oil, no discount, net_30, FOB, by sea, 2027-03-01"
EXTRACT_OK = {
    "payment_terms": "net_30", "incoterms": "FOB", "shipping_method": "sea", "eta_date": "2027-03-01",
    "line_items": [{"reference": "fish oil", "cases": 10, "sku": None}],
    "discount_kind": "none", "reply_language": "English",
}


def confirm(*args):
    return asyncio.run(confirm_order(*args))


def drive_to_confirm(db, llm=None):
    llm = llm or FakeLLM(json_replies=[dict(EXTRACT_OK)], text_reply="Looks good — press Confirm.")
    s = db.create_session("s1", "ps-1")
    bundle = load_bundle(db, "ps-1", "u-a")
    events = draft_order(db, llm, bundle, s, ORDER_MESSAGE)
    done = events[-1]
    assert done["type"] == "done" and done["stage"] == "confirm" and done["confirm_token"]
    return bundle, done


def test_turn_reaches_confirm(db):
    bundle, done = drive_to_confirm(db)
    assert done["draft"]["total"] == 1000 and done["gaps"] == []
    s = db.session("s1")
    assert s["stage"] == "confirm" and s["confirm_hash"] and s["slots"]["line_items"]


def test_confirm_creates_one_order_and_burns_the_token(db):
    bundle, done = drive_to_confirm(db)
    token = done["confirm_token"]
    r = confirm(db, bundle, db.session("s1"), token)
    assert r["state"] == "submitted" and r["po_number"].startswith("PO-")
    po = db.po(r["po_id"])
    assert po and po.status == "submitted" and po.total_amount == 1000
    assert [i["sku"] for i in db.po_items(po.id)] == ["FO-100"]
    assert db.po_events(po.id)[0]["kind"] == "submitted"
    session = db.session("s1")
    assert session["stage"] == "submitted" and session["po_id"] == po.id and session["confirm_token"] is None
    with db.engine.connect() as conn:
        stored = conn.execute(text("select confirm_token from purchase_orders where id = :id"), {"id": po.id}).scalar_one()
    assert stored == token
    # 同一令牌再点一次：交回这一张，不另建。
    r2 = confirm(db, bundle, db.session("s1"), token)
    assert r2["state"] == "done" and r2["po_id"] == r["po_id"] and len(db.list_pos()) == 1


def test_http_retry_returns_the_same_order_once_in_the_transcript(db):
    from fastapi.testclient import TestClient

    from backend.app import create_app

    db.upsert_user("u-a", "dist-1", "Ada")
    llm = FakeLLM(json_replies=[dict(EXTRACT_OK)], text_reply="ok")
    session = db.create_session("s1", "ps-1", "u-a")
    bundle = load_bundle(db, "ps-1", "u-a")
    token = draft_order(db, llm, bundle, session, ORDER_MESSAGE)[-1]["confirm_token"]
    c = TestClient(create_app(db=db, llm=llm))
    first = c.post("/api/sessions/s1/confirm", params={"user_id": "u-a"}, json={"token": token})
    second = c.post("/api/sessions/s1/confirm", params={"user_id": "u-a"}, json={"token": token})
    assert first.status_code == 200 and first.json()["state"] == "submitted"
    body = second.json()
    assert body["state"] == "done" and body["po_id"] == first.json()["po_id"]
    assert body["message"].startswith("Done — placed as")
    assert [row["content"] for row in db.session("s1")["history"]].count("(confirm)") == 1
    assert len(db.list_pos()) == 1


def test_retry_with_a_stale_session_returns_the_existing_order(db):
    bundle, done = drive_to_confirm(db)
    stale = db.session("s1")
    token = done["confirm_token"]
    first = confirm(db, bundle, stale, token)
    second = confirm(db, bundle, stale, token)
    assert first["state"] == "submitted" and second["state"] == "done"
    assert second["po_id"] == first["po_id"] and len(db.list_pos()) == 1


def test_failed_submit_rolls_the_token_and_the_order_back(db):
    bundle, done = drive_to_confirm(db)
    token = done["confirm_token"]
    po = PurchaseOrder(
        id="po-fail", po_number="PO-FAIL", brand_id="brand-1", distributor_id="dist-1", partnership_id="ps-1",
        status="submitted", currency="USD", payment_terms="net_30", incoterms="FOB", shipping_method="sea",
        eta_date=None, ship_to_country="US", notes=None, discount_amount=None, discount_percentage=None,
        subtotal_amount=1000, total_amount=1000,
    )
    items = [{
        "product_id": "missing-product", "sku": "NOPE", "product_name": "Nope", "quantity": 1,
        "case_price": 1.0, "line_total": 1.0, "case_pack": 1,
    }]
    with pytest.raises(IntegrityError):
        db.commit_confirmed_order(
            session_id="s1", confirm_token=token, po=po, items=items, rule_snapshot=[], event={"total": 1},
        )
    session = db.session("s1")
    assert session["confirm_token"] == token and session["stage"] == "confirm" and session["po_id"] is None
    assert db.list_pos() == []
    placed = confirm(db, bundle, session, token)
    assert placed["state"] == "submitted" and len(db.list_pos()) == 1


def test_double_click_races_produce_exactly_one_order(db):
    bundle, done = drive_to_confirm(db)
    session = db.session("s1")
    results = []

    def click():
        results.append(confirm(db, bundle, session, done["confirm_token"]))

    threads = [threading.Thread(target=click) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(row["state"] for row in results) == ["done"] * 5 + ["submitted"]
    assert len({row["po_id"] for row in results}) == 1
    assert len(db.list_pos()) == 1


def test_wrong_or_missing_token_is_refused(db):
    bundle, done = drive_to_confirm(db)
    assert confirm(db, bundle, db.session("s1"), "not-the-token")["state"] == "used"
    assert len(db.list_pos()) == 0


def test_expired_token_is_refused(db):
    bundle, done = drive_to_confirm(db)
    db.update_session("s1", confirm_expires_at=datetime(2020, 1, 1, tzinfo=UTC))
    assert confirm(db, bundle, db.session("s1"), done["confirm_token"])["state"] == "expired"


def test_price_change_between_draft_and_click_is_refused(db):
    bundle, done = drive_to_confirm(db)
    # 从展示到点击期间，目录价发生了变化。
    p = next(x for x in db.products("brand-1") if x.id == "p-fo")
    db.upsert_product("brand-1", p.model_copy(update={"case_price": 120}))
    bundle = load_bundle(db, "ps-1", "u-a")
    r = confirm(db, bundle, db.session("s1"), done["confirm_token"])
    assert r["state"] == "changed" and r["draft"]["total"] == 1200
    assert len(db.list_pos()) == 0 and db.session("s1")["stage"] == "gathering"


def test_rule_added_between_draft_and_click_is_refused(db):
    bundle, done = drive_to_confirm(db)
    db.upsert_rule("brand-1", CommercialRule(id="r-min", name="min", rule_type="min_order_value", rule_config={"min": 5000}, severity="block"))
    r = confirm(db, load_bundle(db, "ps-1", "u-a"), db.session("s1"), done["confirm_token"])
    assert r["state"] == "changed" and any("below" in g for g in r["gaps"])


def test_extraction_failure_keeps_previous_slots(db):
    llm = FakeLLM(json_replies=[dict(EXTRACT_OK)], text_reply="ok")
    s = db.create_session("s1", "ps-1")
    bundle = load_bundle(db, "ps-1", "u-a")
    draft_order(db, llm, bundle, s, ORDER_MESSAGE)
    llm.fail_json = True
    events = draft_order(db, llm, bundle, db.session("s1"), "and make it quick")
    assert any(event["type"] == "warning" for event in events)
    assert events[-1]["slots"]["line_items"][0]["sku"] == "FO-100"


def test_unsourced_terms_are_asked_only_after_quantities_are_settled(db):
    item = {"reference": "fish oil", "cases": 1, "sku": None}
    session = db.create_session("staged", "ps-1")
    bundle = load_bundle(db, "ps-1", "u-a")
    llm = FakeLLM(json_replies=[
        {**EXTRACT_OK, "line_items": [item], "evidence": {"incoterms": "FOB"}},
        {"line_items": [], "accept_moq": True, "reply_language": "中文"},
        {"line_items": [], "accept_moq": True, "reply_language": "中文"},
        {"line_items": [], "shipping_method": "sea", "incoterms": "CIF", "reply_language": "中文",
         "evidence": {"shipping_method": "海运", "incoterms": "CIF"}},
        {"line_items": [], "payment_terms": "net_30", "eta_date": "2030-03-01", "discount_kind": "none",
         "evidence": {"payment_terms": "收货后30天付款", "eta_date": "2030年3月1日"}, "reply_language": "中文"},
    ])
    first = draft_order(db, llm, bundle, session, "鱼油一箱")[-1]
    assert first["stage"] == "gathering" and first["confirm_token"] is None
    draft = first["draft"]
    assert draft["subtotal"] == 100
    assert all(draft[key] is None for key in (
        "payment_terms", "incoterms", "shipping_method", "requested_date", "eta_date", "discount", "total",
    ))
    assert [g["kind"] for g in draft["gaps"]] == ["below_moq"]
    question = draft_order(db, llm, bundle, db.session("staged"), "起订量是多少？")[-1]
    assert question["draft"]["lines"][0]["cases"] == 1
    second = draft_order(db, llm, bundle, db.session("staged"), "就按起订量")[-1]
    assert second["draft"]["lines"][0]["cases"] == 9
    assert len(second["gaps"]) == 5 and not second["confirm_token"]
    third = draft_order(db, llm, bundle, db.session("staged"), "CIF，海运")[-1]
    assert len(third["gaps"]) == 3 and not third["confirm_token"]
    last = draft_order(db, llm, bundle, db.session("staged"), "收货后30天付款，2030年3月1日到货，按目录价")[-1]
    assert last["stage"] == "confirm" and last["draft"]["sources"]["shipping_method"] == "customer"
    result = confirm(db, bundle, db.session("staged"), last["confirm_token"])
    po = db.po(result["po_id"])
    assert po.requested_date == "2030-03-01" and po.eta_date is None and po.total_amount == 900
    assert db.po_events(po.id)[0]["data"]["evidence"]["shipping_method"] == "海运"


def test_explicit_brand_terms_and_legacy_defaults(db):
    settings = AgentSettings(payment_terms="50_50", incoterms="CIF", shipping_method="sea", eta_days=60)
    db.put_settings("brand-1", settings)
    assert db.settings("brand-1") == settings
    session = db.create_session("brand", "ps-1")
    llm = FakeLLM(json_replies=[{**EXTRACT_OK, "payment_terms": None, "incoterms": None,
                                "shipping_method": None, "eta_date": None}])
    done = draft_order(db, llm, load_bundle(db, "ps-1", "u-a"), session, "10 cases of fish oil, no discount")[-1]
    assert done["draft"]["sources"]["payment_terms"] == "brand_settings"
    assert done["draft"]["sources"]["eta_date"] == "calculated"
    assert done["confirm_token"]
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE brand_agent_settings SET explicit_terms=NULL WHERE brand_id='brand-1'"))
    assert db.settings("brand-1") == AgentSettings()
    changed = confirm(db, load_bundle(db, "ps-1", "u-a"), db.session("brand"), done["confirm_token"])
    assert changed["state"] == "changed" and not db.list_pos()


def test_recent_orders_only_suggest_terms_until_accepted(db):
    bundle = load_bundle(db, "ps-1", "u-a")
    for i in range(3):
        session = db.create_session(f"old-{i}", "ps-1")
        llm = FakeLLM(json_replies=[dict(EXTRACT_OK)])
        draft = draft_order(db, llm, bundle, session, ORDER_MESSAGE)[-1]
        assert confirm(db, bundle, db.session(session["id"]), draft["confirm_token"])["state"] == "submitted"
    session = db.create_session("repeat", "ps-1")
    llm = FakeLLM(json_replies=[
        {"line_items": EXTRACT_OK["line_items"], "reply_language": "中文"},
        {"line_items": [], "accept_terms": ["shipping_method", "incoterms"], "reply_language": "中文"},
        {"line_items": [], "accept_terms": ["shipping_method", "incoterms"], "reply_language": "中文"},
    ])
    first = draft_order(db, llm, bundle, session, "鱼油10箱")[-1]["draft"]
    assert first["incoterms"] is None and first["proposals"]["incoterms"] == "FOB"
    question = draft_order(db, llm, bundle, db.session("repeat"), "上次是怎么运的？")[-1]["draft"]
    assert question["incoterms"] is None and question["shipping_method"] is None
    second = draft_order(db, llm, bundle, db.session("repeat"), "贸易术语和运输方式沿用上次的")[-1]["draft"]
    assert second["payment_terms"] is None
    assert second["incoterms"] == "FOB" and second["shipping_method"] == "sea"
    assert second["sources"]["incoterms"] == "customer"


