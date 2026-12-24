"""通过 HTTP 校验前端使用的桌面数据。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.contract import ingest_extraction
from backend.llm import FakeLLM
from backend.resilience import budget_text
from backend.schemas import Partnership, Product


def client(db, llm=None) -> TestClient:
    return TestClient(create_app(db=db, llm=llm or FakeLLM()))


def test_quota_reports_the_org_day(db, monkeypatch):
    assert client(db).get("/api/quota", params={"org_id": "dist-1"}).json() == {
        "exhausted": False, "message": None,
    }
    monkeypatch.setenv("KA_ACCOUNT_ORG_DAILY_TOKENS", "1")
    monkeypatch.setattr(
        db, "org_daily_usage",
        lambda _org: {"total_tokens": 5, "estimated_cost_cents": 0, "unknown_usage_calls": 0},
    )
    assert client(db).get("/api/quota", params={"org_id": "dist-1"}).json() == {
        "exhausted": True, "message": budget_text("org"),
    }


def test_meta_lists_desk_configuration(db):
    from backend import service

    body = client(db).get("/api/meta").json()
    assert "models" not in body
    assert "default_model" not in body
    assert "停产" in body["product_statuses"]
    assert body["memory_kinds"]["preference"] == "Preference"
    assert body["max_images"] == service.MAX_IMAGES


def test_a_turn_rejects_more_images_than_meta(db):
    from backend import service

    db.upsert_user("u-a", "dist-1", "Ada")
    sid = service.new_session(db, "ps-1", "u-a")["id"]
    cap = service.MAX_IMAGES
    images = [f"data:image/png;base64,xx{i}" for i in range(cap + 1)]
    resp = client(db).post(f"/api/sessions/{sid}/message", params={"user_id": "u-a"}, json={"message": "hi", "images": images})
    assert resp.status_code == 400
    assert str(cap) in resp.json()["detail"]


def test_catalog_filters_and_needs_no_partnership(db, make_db):
    c = client(db)
    listed = c.get("/api/catalog").json()
    assert {x["sku"] for x in listed["items"]} == {"FO-100", "SR-200", "SR-201", "NP-300", "GS-010", "GU-020", "OLD-900"}
    assert {x["brand_name"] for x in listed["items"]} == {"Brand"}

    native = c.get("/api/catalog", params={"q": "鱼油"}).json()
    assert [x["sku"] for x in native["items"]] == ["FO-100"]

    retired = c.get("/api/catalog", params={"status": "停产"}).json()
    assert [x["sku"] for x in retired["items"]] == ["OLD-900"]

    bare = make_db("bare")
    bare.upsert_brand("b-solo", "Solo Foods")
    bare.upsert_product("b-solo", Product(id="p-1", sku="SF-1", product_name_en="Oat Drink", product_name_native="Haferdrink"))
    solo = client(bare)
    assert solo.get("/api/partnerships").json() == []
    assert solo.get("/api/catalog").json()["items"][0]["product_name_native"] == "Haferdrink"


def test_sessions_list_is_newest_first(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    c = client(db)
    first = c.post("/api/sessions", json={"partnership_id": "ps-1", "user_id": "u-a"}).json()["id"]
    second = c.post("/api/sessions", json={"partnership_id": "ps-1", "user_id": "u-a"}).json()["id"]
    rows = c.get("/api/sessions", params={"partnership_id": "ps-1", "user_id": "u-a"}).json()
    assert [r["id"] for r in rows[:2]] == [second, first]
    assert "history" not in rows[0]


def test_dropping_a_standalone_chart_leaves_the_report_chart(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    c = client(db)
    sid = c.post("/api/sessions", json={"partnership_id": "ps-1", "user_id": "u-a"}).json()["id"]
    option = {"series": [{"type": "line", "data": [1]}]}
    db.update_session(sid, history=[
        {"role": "user", "content": "画两张图"},
        {"role": "assistant", "content": "好的", "charts": [
            {"id": "chart_001", "title": "销量", "echarts_option": option},
            {"id": "chart_002", "title": "占比", "echarts_option": option},
        ]},
        {"role": "assistant", "content": "月报", "report_draft": True, "charts": [
            {"id": "chart_001", "title": "月报趋势", "echarts_option": option},
        ], "query_charts": [
            {"id": "chart_009", "title": "渠道", "echarts_option": option},
        ]},
    ])
    dropped = c.post(
        f"/api/sessions/{sid}/charts/drop",
        params={"user_id": "u-a"},
        json={"history_index": 1, "chart_id": "chart_001"},
    )
    assert dropped.status_code == 200
    assert [chart["title"] for chart in db.session(sid)["history"][1]["charts"]] == ["占比"]
    refused = c.post(
        f"/api/sessions/{sid}/charts/drop",
        params={"user_id": "u-a"},
        json={"history_index": 2, "chart_id": "chart_001"},
    )
    assert refused.status_code == 404
    assert c.post(
        f"/api/sessions/{sid}/charts/drop",
        params={"user_id": "u-a"},
        json={"history_index": 2, "chart_id": "chart_009"},
    ).status_code == 200
    report = db.session(sid)["history"][2]
    assert report["charts"][0]["title"] == "月报趋势"
    assert "query_charts" not in report


def test_orders_include_the_submitted_day(db):
    from datetime import timedelta

    from backend.po.check import run_code_check
    from backend.po.slots import Discount, LineItemSlot, PoSlots
    from backend.po.submit import create_and_submit_po
    from backend.po.turn import load_bundle

    bundle = load_bundle(db, "ps-1", "u-a")
    slots = PoSlots(
        line_items=[LineItemSlot(reference="FO-100", cases=20)], discount=Discount(kind="none"),
        payment_terms="net_30", incoterms="FOB", shipping_method="sea", eta_date="2030-04-01",
    )
    check = run_code_check(slots=slots, catalog=bundle.catalog, rules=bundle.rules, partnership_id="ps-1", ship_to_country="US")
    result = create_and_submit_po(db, partnership=bundle.partnership, settings=bundle.settings, slots=slots, check=check)
    submitted_at = db.po(result.po_id).submitted_at
    assert submitted_at.tzinfo is not None and submitted_at.utcoffset() == timedelta(0)

    db.upsert_user("u-a", "dist-1", "Ada")
    body = client(db).get("/api/orders", params={"partnership_id": "ps-1", "user_id": "u-a"}).json()
    row = next(o for o in body if o["po_number"] == result.po_number)
    assert row["submitted_at"].startswith(submitted_at.date().isoformat())
    assert row["items"][0]["sku"] == "FO-100"


def test_contract_detail_shows_the_next_discount_and_derived_rules(db, partnership: Partnership):
    rec = ingest_extraction(
        db,
        {
            "minimum_order_quantities": [{"quantity": 500, "unit": "USD", "applies_per": "per_order"}],
            "commercial_discount_rules": [{
                "title": "Container sequence discount",
                "tiers": [{"from_container": 1, "to_container": 2, "discount_percent": 3}],
            }],
        },
        brand_id=partnership.brand_id, partnership_id=partnership.id, title="Distribution 2026",
    )
    db.upsert_user("u-a", "dist-1", "Ada")
    body = client(db).get(f"/api/contracts/{rec.contract.id}", params={"user_id": "u-a"}).json()
    assert body["contract"]["title"] == "Distribution 2026"
    assert body["next_discount"]["percent"] == 3
    assert len(body["terms"]["discount_rules"]) == 1
    assert any(r["rule_type"] == "min_order_value" for r in body["rules"])


def test_contract_upload_records_ocr_and_extraction_on_an_inline_run(db, monkeypatch):
    from importlib import import_module

    db.upsert_user("u-a", "dist-1", "Ada")
    db.upsert_partnership(Partnership(
        id="ps-other", brand_id="brand-1", distributor_id="dist-2",
        brand_name="Brand", distributor_name="Other", ship_to_country="US", currency="USD",
    ))
    db.upsert_user("u-other", "dist-2", "Other")
    monkeypatch.setenv("GLM_API_KEY", "test-key")
    monkeypatch.setenv("GLM_BASE_URL", "https://ocr.example/layout_parsing")
    async def parsed(*_args, **_kwargs):
        return {
            "layout_details": [[{"label": "text", "content": "Minimum order USD 500."}]],
            "usage": {"prompt_tokens": 45000, "completion_tokens": 5000},
        }

    monkeypatch.setattr("backend.llm.client.GLMOCRClient.parse", parsed)
    fake = FakeLLM(json_replies=[{
        "minimum_order_quantities": [{"quantity": 500, "unit": "USD", "applies_per": "per_order"}],
        "commercial_discount_rules": [],
        "allowed_countries": [],
        "excluded_countries": [],
        "field_evidence": {},
        "confidence_score": 1.0,
    }])
    monkeypatch.setattr(import_module("backend.router.contract_router"), "deepseek_client", lambda: fake)
    c = client(db, fake)
    bad = c.post(
        "/api/partnerships/ps-1/contracts", files={"file": ("agreement.pdf", b"%PDF", "application/pdf")},
        data={"user_id": "u-other"},
    )
    assert bad.status_code == 400
    result = c.post(
        "/api/partnerships/ps-1/contracts", files={"file": ("agreement.pdf", b"%PDF", "application/pdf")},
        data={"user_id": "u-a"},
    )
    assert result.status_code == 200, result.text
    runs = db.list_agent_runs("dist-1", user_id="u-a", status=None, limit=10)
    assert len(runs) == 1 and runs[0]["status"] == "succeeded"
    assert result.json()["run_id"] == runs[0]["id"]
    trace = db.run_trace("dist-1", runs[0]["id"])
    assert trace["outbox"] == []
    assert {call["model"] for call in trace["model_calls"]} == {"glm-ocr", "deepseek-flash"}
    assert next(call for call in trace["model_calls"] if call["model"] == "glm-ocr")["usage_source"] == "actual"
    assert db.org_daily_usage("dist-1")["total_tokens"] >= 50000


def test_chats_and_memories_belong_to_one_person(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    db.upsert_user("u-b", "dist-1", "Bea")
    c = client(db)
    assert {row["name"] for row in c.get("/api/users", params={"distributor_id": "dist-1"}).json()} == {"Ada", "Bea"}
    ada = c.post("/api/sessions", json={"partnership_id": "ps-1", "user_id": "u-a"}).json()["id"]
    c.post("/api/sessions", json={"partnership_id": "ps-1", "user_id": "u-b"})
    assert [row["id"] for row in c.get("/api/sessions", params={"partnership_id": "ps-1", "user_id": "u-a"}).json()] == [ada]
    assert c.post("/api/sessions", json={"partnership_id": "ps-1", "user_id": "missing"}).status_code == 400
    c.post("/api/partnerships/ps-1/memories", json={"content": "Ada likes sea freight", "kind": "fact", "user_id": "u-b"}, headers={"X-User-Id": "u-a"})
    c.post("/api/partnerships/ps-1/memories", json={"content": "Bea likes air freight", "kind": "fact"}, headers={"X-User-Id": "u-b"})
    seen = c.get("/api/partnerships/ps-1/memories", params={"user_id": "u-b"}, headers={"X-User-Id": "u-a"}).json()
    assert [row["content"] for row in seen["active"]] == ["Ada likes sea freight"]
    assert "Bea" not in seen["block"]
    # The order list is the partnership's, so both people still see it.
    assert c.get("/api/orders", params={"partnership_id": "ps-1", "user_id": "u-a"}).status_code == 200


def test_memory_round_trip(db):
    db.upsert_user("u-a", "dist-1", "Ada")
    c = client(db)
    assert c.get("/api/partnerships/ps-1/memories", headers={"X-User-Id": "u-a"}).json()["active"] == []
    saved = c.post(
        "/api/partnerships/ps-1/memories",
        json={"content": "Prefers air freight for launches", "kind": "preference", "user_id": "u-b"},
        headers={"X-User-Id": "u-a"},
    ).json()
    assert saved["content"] == "Prefers air freight for launches" and saved["source"] == "user"
    assert saved["user_id"] == "u-a"
    active = c.get("/api/partnerships/ps-1/memories", headers={"X-User-Id": "u-a"}).json()
    assert "Prefers air freight for launches" in active["block"]
    assert c.patch(f"/api/memories/{saved['id']}", json={"active": False}, headers={"X-User-Id": "u-a"}).status_code == 200
    after = c.get("/api/partnerships/ps-1/memories", headers={"X-User-Id": "u-a"}).json()
    assert after["active"] == [] and after["inactive"][0]["is_active"] is False
    assert c.post("/api/partnerships/ps-1/memories", json={"content": "  ", "kind": "fact"}, headers={"X-User-Id": "u-a"}).status_code == 400


def test_memory_http_uses_the_header_and_refuses_other_people(db):
    from backend.memory import remember

    db.upsert_user("u-a", "dist-1", "Ada")
    db.upsert_user("u-b", "dist-1", "Bea")
    db.upsert_partnership(Partnership(
        id="ps-other", brand_id="brand-1", distributor_id="dist-2",
        brand_name="Brand", distributor_name="Other", ship_to_country="US", currency="USD",
    ))
    db.upsert_user("u-other", "dist-2", "Other")
    c = client(db)
    ada = c.post(
        "/api/partnerships/ps-1/memories",
        json={"content": "Ada ships by air", "kind": "fact", "user_id": "u-b"},
        headers={"X-User-Id": "u-a"},
    ).json()
    bea = c.post(
        "/api/partnerships/ps-1/memories",
        json={"content": "Bea wants pallets", "kind": "fact"},
        headers={"X-User-Id": "u-b"},
    ).json()
    shared = remember(db, "ps-1", "Warehouse closes in July")
    seen = c.get("/api/partnerships/ps-1/memories", params={"user_id": "u-b"}, headers={"X-User-Id": "u-a"}).json()
    assert [row["content"] for row in seen["active"]] == ["Ada ships by air"]
    assert shared.content in seen["block"] and bea["content"] not in seen["block"]
    assert db.memory(shared.id).last_recalled_at is None
    assert c.get("/api/partnerships/ps-1/memories", params={"user_id": "u-a"}).status_code == 422
    ignored = c.post(
        "/api/partnerships/ps-1/memories", headers={"X-User-Id": "u-a"},
        json={"content": "仅看头部", "user_id": ["u-b"]},
    )
    assert ignored.status_code == 200 and ignored.json()["user_id"] == "u-a"
    assert c.get("/api/partnerships/ps-1/memories", headers={"X-User-Id": "u-other"}).status_code == 400
    assert c.patch(f"/api/memories/{bea['id']}", json={"active": False}, headers={"X-User-Id": "u-a"}).status_code == 404
    assert c.delete(f"/api/memories/{bea['id']}", headers={"X-User-Id": "u-a"}).status_code == 404
    assert c.patch(f"/api/memories/{shared.id}", json={"active": False}, headers={"X-User-Id": "u-a"}).status_code == 404
    assert c.delete(f"/api/memories/{shared.id}", headers={"X-User-Id": "u-a"}).status_code == 404
    assert c.patch(f"/api/memories/{ada['id']}", json={"active": False}, headers={"X-User-Id": "u-a"}).status_code == 200


def test_report_confirm_and_delete(db, partnership: Partnership):
    db.upsert_user("u-a", "dist-1", "Ada")
    db.upsert_partnership(Partnership(
        id="ps-other", brand_id="brand-1", distributor_id="dist-2",
        brand_name="Brand", distributor_name="Other", ship_to_country="US", currency="USD",
    ))
    db.upsert_user("u-other", "dist-2", "Other")
    c = client(db)
    csv = b"SKU,Units sold,Sales (USD)\nFO-100,120,1200\nSR-200,30,1500\n"
    denied = c.post(
        "/api/partnerships/ps-1/reports/preview",
        files={"file": ("aug.csv", csv, "text/csv")},
        data={"period": "2025-08", "user_id": "u-other"},
    )
    assert denied.status_code == 400
    preview = c.post(
        "/api/partnerships/ps-1/reports/preview",
        files={"file": ("aug.csv", csv, "text/csv")},
        data={"period": "2025-08", "user_id": "u-a"},
    ).json()
    assert preview["fact_count"] == 4

    saved = c.post(
        "/api/partnerships/ps-1/reports",
        files={"file": ("aug.csv", csv, "text/csv")},
        data={"period": "2025-08", "title": "August", "user_id": "u-a"},
    ).json()
    assert saved["title"] == "August" and saved["status"] == "draft"
    assert c.get(f"/api/reports/{saved['id']}", params={"user_id": "u-other"}).status_code == 400
    out = c.post(f"/api/reports/{saved['id']}/confirm", params={"user_id": "u-a"}).json()
    assert out["confirmed"] == 4
    facts = c.get("/api/partnerships/ps-1/facts", params={"user_id": "u-a"}).json()
    assert len(facts) == 4
    assert c.delete(f"/api/reports/{saved['id']}", params={"user_id": "u-a"}).status_code == 204
    assert db.report(saved["id"]) is None


def test_confirming_chat_drafts_files_them(db):
    from backend import service

    db.upsert_user("u-a", "dist-1", "Ada")
    sid = service.new_session(db, "ps-1", "u-a")["id"]
    extraction = {
        "term_start_date": "2026-01-01",
        "term_end_date": "2027-12-31",
        "territory_text": "Sweden",
        "allowed_countries": ["SE"],
        "excluded_countries": [],
        "minimum_order_quantities": [{"quantity": 500, "unit": "USD", "applies_per": "per_order"}],
        "commercial_discount_rules": [{
            "title": "Container sequence", "applies_per": "each_contract_year", "basis": "shipping_container_sequence",
            "tiers": [{"from_container": 1, "to_container": 2, "discount_percent": 3}],
        }],
        "product_price_list": [],
    }
    filing = {
        "pending_id": "cp_test", "title": "Draft", "file_name": "agreement.txt", "confirmed": False,
        "term_start_date": "2026-01-01", "discount_rules": extraction["commercial_discount_rules"],
        "moqs": extraction["minimum_order_quantities"],
        "territories": [{"country_code": "SE", "kind": "allowed"}], "price_list": [],
    }
    db.update_session(sid, history=[
        {
            "role": "assistant", "content": "ready", "contract": filing,
            "contract_pending": {"id": "cp_test", "extraction": extraction, "chunks": [], "file_name": "agreement.txt"},
        },
        {
            "role": "assistant", "content": "# September\n\nSold well.", "report_draft": True, "report_pending_id": "rp_test",
            "charts": [{"id": "chart_001", "title": "Units", "subtitle": "", "echarts_option": {"series": [{"data": [1]}]}}],
        },
    ])
    c = client(db)
    loaded = c.get(f"/api/sessions/{sid}", params={"user_id": "u-a"}).json()
    assert "contract_pending" not in loaded["history"][0]
    assert loaded["history"][0]["contract"]["pending_id"] == "cp_test"

    edited = {**filing, "title": "Nordic edited", "discount_rules": [{
        **extraction["commercial_discount_rules"][0],
        "tiers": [{"from_container": 1, "to_container": 2, "discount_percent": 8}],
    }]}
    filed = c.post(f"/api/sessions/{sid}/confirm-contract", params={"user_id": "u-a"}, json={"pending_id": "cp_test", "filing": edited}).json()
    assert filed["contract"]["confirmed"] is True and filed["contract"]["title"] == "Nordic edited"
    listed = c.get("/api/partnerships/ps-1/contracts", params={"user_id": "u-a"}).json()
    assert listed[0]["id"] == filed["contract_id"] and listed[0]["title"] == "Nordic edited"
    detail = c.get(f"/api/contracts/{filed['contract_id']}", params={"user_id": "u-a"}).json()
    assert detail["terms"]["discount_rules"][0]["tiers"][0]["discount_percent"] == 8

    assert c.post(f"/api/sessions/{sid}/confirm-report", params={"user_id": "u-a"}, json={"pending_id": "rp_test", "text": "  "}).status_code == 400
    saved = c.post(f"/api/sessions/{sid}/confirm-report", params={"user_id": "u-a"}, json={
        "pending_id": "rp_test", "title": "September review", "text": "# September\n\nEdited.",
        "charts": [{"id": "chart_001", "title": "Units", "subtitle": "month", "echarts_option": {"series": [{"data": [3]}]}}],
    }).json()
    writes = c.get("/api/partnerships/ps-1/narratives", params={"user_id": "u-a"}).json()
    assert writes[0]["id"] == saved["id"] and writes[0]["title"] == "September review"
    assert "Edited." in writes[0]["body"] and writes[0]["charts"][0]["title"] == "Units"
    again = c.post(f"/api/sessions/{sid}/confirm-report", params={"user_id": "u-a"}, json={
        "pending_id": "rp_test", "title": "September review", "text": "Second draft.", "charts": [],
    }).json()
    assert again["id"] == saved["id"]
    assert len(c.get("/api/partnerships/ps-1/narratives", params={"user_id": "u-a"}).json()) == 1


def test_purchase_draft_reload_preserves_only_supported_terms(db):
    from backend.services.chat_run import work_chat

    products = [
        ("玉米方块", 51.99, 10), ("Life 谷物", 46.96, 5),
        ("金脆风味燕麦", 49.97, 10), ("快熟燕麦片", 43.58, 2),
    ]
    for i, (name, price, minimum) in enumerate(products):
        db.upsert_product("brand-1", Product(
            id=f"oats-{i}", sku=f"Q-{i}", product_name_native=name, case_price=price, case_pack=1,
            moq_units=minimum,
        ))
    db.upsert_user("u-a", "dist-1", "Ada")
    db.create_session("oats", "ps-1", "u-a")
    db.update_session("oats", title="采购", tags=[])
    plan = {"tasks": [{"id": "p", "name": "po_agent", "input": {"message": "CIF, sea, 50_50"}, "depends_on": []}]}
    llm = FakeLLM(json_replies=[
        plan,
        {"line_items": [{"reference": name, "cases": 1, "sku": None} for name, _, _ in products],
         "incoterms": "CIF", "shipping_method": "sea", "payment_terms": "50_50", "reply_language": "中文"},
        plan,
        {"line_items": [], "accept_moq": True, "reply_language": "中文"},
    ], text_reply="已整理采购草稿。")
    http = client(db, llm)
    params = {"user_id": "u-a"}

    def turn(message):
        opened = http.post("/api/sessions/oats/message", params=params, json={"message": message})
        assert opened.status_code == 202
        assert work_chat(db, llm, opened.json()["run_id"])
        session = http.get("/api/sessions/oats", params=params).json()
        assert session["stage"] == "gathering" and not session["confirm_token"]
        return session["history"][-1]["order_draft"]

    first = turn("我要采购玉米方块、Life 谷物、金脆风味燕麦、快熟燕麦片各一箱")
    assert first["subtotal"] == 192.50 and first["total"] is None
    assert not any(first[k] for k in ("payment_terms", "shipping_method", "incoterms", "eta_date"))
    assert [gap["kind"] for gap in first["gaps"]] == ["below_moq"] * 4
    answer = llm.calls[-1]
    assert "只追问 gaps_detail" in answer["system"]
    assert '"moq_total_cases": 27' in answer["messages"][-1]["content"]
    second = turn("好的，就按最低起订量来")
    assert [row["cases"] for row in second["lines"]] == [10, 5, 10, 2]
    assert len(second["gaps"]) == 5
    assert not db.list_pos()
