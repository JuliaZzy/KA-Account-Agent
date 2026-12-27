"""用独立的采购明细复核海纳分销的 Quaker 模拟月报。"""

import csv
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from backend.schemas import Partnership, Product, PurchaseOrder, SalesReport
from scripts.seed_quaker import seed

PID = "ps-haina-quaker"
BRAND = "off-quaker"


@pytest.fixture
def quaker(make_db):
    db = make_db()
    db.upsert_partnership(Partnership(
        id=PID, brand_id=BRAND, distributor_id="dist-haina", brand_name="Quaker",
        distributor_name="海纳分销", ship_to_country="CN", currency="USD",
    ))
    fields = ("id", "sku", "product_name_en", "case_pack", "case_price", "moq_units")
    with (Path(__file__).parents[1] / "eval/fixtures/products.csv").open(encoding="utf-8") as src:
        db.upsert_products(BRAND, [
            Product(**{k: row[k] for k in fields}) for row in csv.DictReader(src) if row["brand_id"] == BRAND
        ])
    return db


def test_quaker_monthly_stock_and_replay(quaker):
    db = quaker
    seed(db, apply=False)
    assert not db.reports(PID) and not db.list_pos(PID)
    # 复现原演示库的情况，待付款的货已经入库，仅提交的订单还没到。
    p = db.products(BRAND)[0]
    for status in ("awaiting_payment", "submitted"):
        total = p.case_price * 100
        po = PurchaseOrder(
            id=status, po_number=status, partnership_id=PID, brand_id=BRAND, distributor_id="dist-haina",
            status=status, currency="USD", payment_terms="net_30", incoterms="FOB", shipping_method="sea",
            eta_date="2024-06-20", ship_to_country="CN", subtotal_amount=total, total_amount=total,
            notes=None, discount_amount=None, discount_percentage=None,
        )
        db.insert_po(po, [dict(product_id=p.id, sku=p.sku, product_name=p.display_name, quantity=100,
                               case_pack=p.case_pack, case_price=p.case_price, line_total=total)], [])
    seed(db, apply=True)
    orders = db.list_pos(PID)
    facts = db.confirmed_facts(PID)
    seed(db, apply=True)
    assert {po.id for po in db.list_pos(PID)} == {po.id for po in orders}
    assert len(db.confirmed_facts(PID)) == len(facts) == len({f.identity() for f in facts})
    months = [f"{y}-{m:02d}" for y in range(2024, 2027) for m in range(1, 13)]
    assert sorted(r.reporting_period for r in db.reports(PID) if r.status == "confirmed") == months

    # 箱数在到货月换算成件数，和各渠道合计的销量一起核算月末库存。
    received = Counter()
    for po in orders:
        if po.status == "submitted":
            continue
        if po.status == "completed":
            assert [e["kind"] for e in db.po_events(po.id)] == ["submitted", "received"]
        for item in db.po_items(po.id):
            received[po.eta_date[:7], item["sku"]] += item["quantity"] * item["case_pack"]
    values = defaultdict(dict)
    for fact in facts:
        values[fact.period_start[:7], fact.sku][fact.metric_key, fact.channel] = fact.numeric_value
    launches = {
        "BRK-5000108030904": "2024-03", "BRK-5000108650713": "2025-04", "BRK-5000108675495": "2026-09",
    }
    channels = ("Tmall", "JD", "Offline")
    for product in db.products(BRAND):
        sku = product.sku
        stock = 0
        for month in months:
            row = values[month, sku]
            if month < launches.get(sku, "2024-01"):
                assert not row
                continue
            sold = sum(row["units_sold", c] for c in channels)
            assert sum(row["revenue", c] for c in channels) > 0
            stock += received[month, sku] - sold
            assert stock == row["stock_on_hand", None] >= sold > 0


def test_quaker_preserves_existing_report(quaker):
    report = SalesReport(
        id="existing", partnership_id=PID, brand_id=BRAND, file_name="existing.csv",
        reporting_period="2025-06", period_start="2025-06-01", period_end="2025-06-30",
    )
    quaker.save_report(report, method="manual", model=None, raw={}, skipped=[], facts=[])
    quaker.confirm_report(report.id)
    with pytest.raises(ValueError):
        seed(quaker, apply=True)
    assert [r.id for r in quaker.reports(PID)] == [report.id]
    assert not quaker.list_pos(PID)
