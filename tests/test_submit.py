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
from backend.schemas import CommercialRule, PurchaseOrder
from tests.support.po_draft import draft_order

EXTRACT_OK = {
    "line_items": [{"reference": "fish oil", "cases": 10, "sku": None}],
    "discount_kind": "none", "reply_language": "English",
}


def confirm(*args):
    return asyncio.run(confirm_order(*args))


def drive_to_confirm(db, llm=None):
    llm = llm or FakeLLM(json_replies=[dict(EXTRACT_OK)], text_reply="Looks good — press Confirm.")
    s = db.create_session("s1", "ps-1")
    bundle = load_bundle(db, "ps-1")
    events = draft_order(db, llm, bundle, s, "10 cases of fish oil, no discount")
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
    token = draft_order(db, llm, bundle, session, "10 cases of fish oil, no discount")[-1]["confirm_token"]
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
    # The world moved: the catalog price changed after the draft was shown.
    p = next(x for x in db.products("brand-1") if x.id == "p-fo")
    db.upsert_product("brand-1", p.model_copy(update={"case_price": 120}))
    bundle = load_bundle(db, "ps-1")
    r = confirm(db, bundle, db.session("s1"), done["confirm_token"])
    assert r["state"] == "changed" and r["draft"]["total"] == 1200
    assert len(db.list_pos()) == 0 and db.session("s1")["stage"] == "gathering"


def test_rule_added_between_draft_and_click_is_refused(db):
    bundle, done = drive_to_confirm(db)
    db.upsert_rule("brand-1", CommercialRule(id="r-min", name="min", rule_type="min_order_value", rule_config={"min": 5000}, severity="block"))
    r = confirm(db, load_bundle(db, "ps-1"), db.session("s1"), done["confirm_token"])
    assert r["state"] == "changed" and any("below" in g for g in r["gaps"])


def test_extraction_failure_keeps_previous_slots(db):
    llm = FakeLLM(json_replies=[dict(EXTRACT_OK)], text_reply="ok")
    s = db.create_session("s1", "ps-1")
    bundle = load_bundle(db, "ps-1")
    draft_order(db, llm, bundle, s, "10 cases of fish oil, no discount")
    llm.fail_json = True
    events = draft_order(db, llm, bundle, db.session("s1"), "and make it quick")
    assert any(event["type"] == "warning" for event in events)
    assert events[-1]["slots"]["line_items"][0]["sku"] == "FO-100"


