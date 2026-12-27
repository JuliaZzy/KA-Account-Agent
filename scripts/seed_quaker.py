"""为海纳分销补齐 Quaker 的 2024–2026 年模拟动销、月末库存及对应补货。

./dev py scripts/seed_quaker.py 只试算，加 --apply 才整批写入。原采购单保留，
历史演示单没有验收事件时按已收货状态和预计到货日入库。新品指该经销商首销。
"""

from __future__ import annotations

import argparse
import calendar
import math
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from random import Random

from sqlalchemy import MetaData, text

from backend.db import Database, utcnow
from backend.po.catalog import Catalog
from backend.po.check import run_code_check
from backend.po.rules import moq_minimum_cases
from backend.schemas import (
    CommercialRule,
    Discount,
    LineItemSlot,
    PoSlots,
    Product,
    PurchaseOrder,
    PurchaseOrderItem,
    ReportFact,
    SalesReport,
)

PID, BRAND, DIST = "ps-haina-quaker", "off-quaker", "dist-haina"
MONTHS = [date(y, m, 1) for y in range(2024, 2027) for m in range(1, 13)]
# 月均件数、冬季敏感度（负值表示夏季旺销）、年增长率、线下占比。
DEMAND = {
    "BRK-0055577101100": (1450, 0.16, 0.083, 0.34),  # 快熟燕麦
    "BRK-0055577105238": (475, -0.12, 0.023, 0.45),  # 多谷物麦片
    "BRK-0055577106617": (975, -0.19, -0.034, 0.49),  # 玉米方脆
    "BRK-0055577113011": (1040, 0.27, 0.061, 0.29),  # 原味即食燕麦
    "BRK-5000108002192": (402, 0.46, 0.027, 0.28),  # 热煮燕麦
    "BRK-5000108030904": (305, 0.22, 0.054, 0.25),  # 大片燕麦
    "BRK-5000108650713": (420, -0.49, 0.126, 0.22),  # 香脆燕麦
    "BRK-5000108675495": (149, 0.38, 0.078, 0.18),  # 微波燕麦
}
LAUNCH = {
    "BRK-5000108030904": date(2024, 3, 21),
    "BRK-5000108650713": date(2025, 4, 10),
    "BRK-5000108675495": date(2026, 9, 8),
}

# 国务院办公厅年度放假安排，按假期首日和天数跨月分配节前购买和假期客流。
HOLIDAYS = {
    "元旦": ((1, 1, 1), (1, 1, 1), (1, 1, 3)),
    "春节": ((2, 10, 8), (1, 28, 8), (2, 15, 9)),
    "清明": ((4, 4, 3), (4, 4, 3), (4, 4, 3)),
    "五一": ((5, 1, 5), (5, 1, 5), (5, 1, 5)),
    "端午": ((6, 8, 3), (5, 31, 3), (6, 19, 3)),
    "中秋": ((9, 15, 3), (10, 1, 8), (9, 25, 3)),
    "国庆": ((10, 1, 7), (10, 1, 8), (10, 1, 7)),
}


def holiday(day: date) -> tuple[float, float, bool]:
    """返回网店和门店的需求倍数，以及当天是否放假。2025 双节合并计算。"""
    online = offline = 1.0
    closed = False
    for name, dates in HOLIDAYS.items():
        if day.year == 2025 and name == "中秋":
            continue
        m, d, length = dates[day.year - 2024]
        offset = (day - date(day.year, m, d)).days
        if name == "春节":
            if -21 <= offset < 0:
                online *= 1.68 if offset < -4 else 0.63
                offline *= 1.52 if offset < -4 else 2.05
            elif length <= offset < length + 8:
                online *= 0.75
                offline *= 0.81
        elif name in ("中秋", "国庆") and -12 <= offset < 0:
            online *= 1.43 if day.year == 2025 else 1.26
            offline *= 1.52 if day.year == 2025 else 1.32
        elif -6 <= offset < 0:
            online *= 1.12
            offline *= 1.18
        if 0 <= offset < length:
            closed = True
            online *= 0.34 if name == "春节" else 0.86
            offline *= 0.65 if name == "春节" else 1.21
    return online, offline, closed


def sell_out(p: Product, first: date, last: date, available: int) -> dict[str, tuple[int, float]]:
    """按逐日客流估算各渠道需求，用促销后的月均成交价核算销售额。"""
    rng = Random(f"sales/{p.sku}/{first}")
    base, winter, growth, stores = DEMAND[p.sku]
    launch = LAUNCH.get(p.sku)
    start = max(first, launch or date(2024, 1, 5))
    age = (first.year - launch.year) * 12 + first.month - launch.month if launch else 12
    ramp = (0.55, 0.76, 0.92)[age] if 0 <= age < 3 else 1
    season = 1 + winter * math.cos((first.month - 1) * math.pi / 6)
    if first.month in (3, 9) and winter < 0:
        season *= 1.15
    daily = base * season * ramp * (1 + growth) ** (first.year - 2024) * rng.uniform(0.89, 1.11) / 30.4
    traffic = [holiday(date(first.year, first.month, d))[:2] for d in range(start.day, last.day + 1)]
    # 期初库存加上本月收货超过四个月的常规需求时做折价促销，新品铺货期除外。
    coverage = available / (daily * len(traffic))
    markdown = min(0.10, max(0, coverage - 4) * 0.025) if age >= 3 else 0
    tmall = rng.uniform(0.52, 0.63)
    online = 1 - stores + 0.015 * (first.year - 2024)
    share = {"Tmall": online * tmall, "JD": online * (1 - tmall), "Offline": 1 - online}
    # 大促期间线上放量，京东偏重 618、天猫偏重双十一，线下只小幅跟促。
    boost = {6: (0.39, 0.68, 0.06), 11: (0.82, 0.57, 0.09), 12: (0.21, 0.16, 0.04)}
    result = {}
    for i, (channel, weight) in enumerate(share.items()):
        promo = boost.get(first.month, (0, 0, 0))[i]
        days = sum(store if channel == "Offline" else web for web, store in traffic)
        sold = round(daily * days * weight * (1 + promo + 3.2 * markdown) * rng.uniform(0.91, 1.09))
        markup = (1.42, 1.39, 1.51)[i] * (1 - promo * 0.19) * (1 - markdown) * rng.uniform(0.967, 1.033)
        price = round(p.case_price / p.case_pack * markup * 1.015 ** (first.year - 2024), 2)
        result[channel] = (sold, round(sold * price, 2))
    return result


def replenish(batch, catalog: Catalog, rules: list[CommercialRule], first: date, lines: list[LineItemSlot]):
    """补货从境内仓陆运，沿用采购模块的目录核价、起订量检查和商业规则。"""
    eta = first.replace(day=5 if first == MONTHS[0] else 3)
    while holiday(eta)[2] or eta.weekday() >= 5:
        eta += timedelta(days=1)
    submitted = datetime(eta.year, eta.month, eta.day, 3, tzinfo=UTC) - timedelta(days=3)
    while holiday(submitted.date())[2] or submitted.weekday() >= 5:
        submitted -= timedelta(days=1)
    received = datetime(eta.year, eta.month, eta.day, 7, tzinfo=UTC)
    # 小批补货全额预付，整批备货预付一半、验收当天结清尾款。
    terms = "100_prepaid" if sum(line.cases for line in lines) < 130 else "50_50"
    slots = PoSlots(line_items=lines, discount=Discount(kind="none"), eta_date=eta.isoformat(),
                    shipping_method="land", payment_terms=terms, incoterms="DDP")
    check = run_code_check(slots=slots, catalog=catalog, rules=rules, partnership_id=PID,
                           ship_to_country="CN", today=submitted.date().isoformat())
    if not check.ready:
        raise ValueError(check.gap_messages)
    advance = check.subtotal if terms == "100_prepaid" else round(check.subtotal / 2, 2)
    po = PurchaseOrder(
        id=f"po-quaker-cn-{first:%Y%m}", po_number=f"PO-QKR-CN-{first:%Y%m}", partnership_id=PID,
        brand_id=BRAND, distributor_id=DIST, status="completed", currency="USD", ship_to_country="CN",
        shipping_method=slots.shipping_method, payment_terms=slots.payment_terms, incoterms=slots.incoterms,
        eta_date=slots.eta_date, submitted_at=submitted, submit_cycle_version=1, notes="模拟数据 · 境内仓补货",
        discount_amount=None, discount_percentage=None, subtotal_amount=check.subtotal,
        total_amount=check.subtotal, prepaid_amount=advance, balance_paid=round(check.subtotal - advance, 2),
    )
    batch["purchase_orders"].append(dict(**po.model_dump(), created_at=submitted, updated_at=received))
    for line in check.lines:
        item = PurchaseOrderItem(
            po_id=po.id, product_id=line.product_id, sku=line.sku, product_name=line.product_name,
            quantity=line.cases, case_price=line.case_price, case_pack=line.case_pack, line_total=line.line_total,
        )
        batch["purchase_order_items"].append(item.model_dump())
    if check.rule_results:
        batch["po_rule_evaluations"].append(dict(
            po_id=po.id, evaluation_context="submission", submit_cycle_version=1,
            snapshot=[r.to_dict() for r in check.rule_results], created_at=submitted,
        ))
    batch["po_events"].extend([
        dict(po_id=po.id, kind="submitted", created_at=submitted,
             data={"total": po.total_amount, "currency": po.currency, "source": "seed_quaker"}),
        dict(po_id=po.id, kind="received", created_at=received,
             data={"verdict": "received_ok_paid" if po.balance_paid else "received_ok",
                   "status": "completed", "remaining": 0}),
    ])


def simulate(catalog: Catalog, rules: list[CommercialRule], receipts: Counter) -> dict[str, list[dict]]:
    batch = defaultdict(list)
    stock = Counter()
    ts = utcnow()
    columns = {"SKU": "sku", "品名": "product", "渠道": "channel",
               "销量": "units", "销售额": "revenue", "月末库存": "stock"}
    mapping = {
        "sheet": "销售与库存", "header_row": 0, "currency": "USD",
        "columns": [{"column": name, "role": role} for name, role in columns.items()],
    }
    for first in MONTHS:
        last = first.replace(day=calendar.monthrange(first.year, first.month)[1])
        period = first.strftime("%Y-%m")
        rid, xid = f"rpt-quaker-cn-{period}", f"ext-quaker-cn-{period}"
        notes = "模拟动销，库存按已收货订单结转。历史演示单缺收货时间时采用预计到货日。"
        for sku, launch in LAUNCH.items():
            if first <= launch <= last:
                notes += f" 本月首销 {catalog.by_sku[sku.lower()].display_name}（{sku}）。"
        if first == MONTHS[-1]:
            notes += " 12 月为整月模拟，包含月末预计销量。"
        report = SalesReport(
            id=rid, brand_id=BRAND, partnership_id=PID, title=f"Quaker 模拟销售与库存 · {period}",
            file_name=f"quaker-cn-{period}.csv", media_type="text/csv", reporting_period=period,
            period_start=first.isoformat(), period_end=last.isoformat(), status="confirmed", notes=notes,
            created_at=ts, updated_at=ts, confirmed_at=ts,
        )
        batch["sales_reports"].append(report.model_dump())
        batch["report_extractions"].append(dict(
            id=xid, report_id=rid, method="manual", model=None, skipped=[], extracted_at=ts,
            raw={"source": "scripts/seed_quaker.py", "simulated": True, "tables": [mapping]},
        ))
        lines = []
        row = 1
        for p in catalog.products:
            if last < LAUNCH.get(p.sku, first):
                continue
            available = stock[p.sku] + receipts[period, p.sku]
            sales = sell_out(p, first, last, available)
            sold = sum(qty for qty, _ in sales.values())
            # 既覆盖当月销量，又让月末至少留出同量库存。历史单多在下旬到货。
            rng = Random(f"stock/{p.sku}/{period}")
            if available < sold * rng.uniform(2.03, 2.24) or (
                stock[p.sku] < sold and LAUNCH.get(p.sku, first) <= first
            ):
                needed = max(sold * rng.uniform(2.38, 3.04) - available, sold - stock[p.sku])
                cases = max(moq_minimum_cases(p.moq_units, p.case_pack) or 1, math.ceil(needed / p.case_pack))
                lines.append(LineItemSlot(reference=p.sku, cases=cases))
                available += cases * p.case_pack
            stock[p.sku] = available - sold
            if not 0 < sold <= stock[p.sku]:
                raise ValueError(f"{period} {p.sku} 销量或库存异常")

            common = dict(report_id=rid, extraction_id=xid, sku=p.sku, product_id=p.id, entity=p.display_name,
                          period_start=report.period_start, period_end=report.period_end, created_at=ts,
                          status="confirmed", source_sheet="销售与库存")
            for channel, (units, revenue) in sales.items():
                row += 1
                for key, value, col, label in (("units_sold", units, 4, "销量"), ("revenue", revenue, 5, "销售额")):
                    fact = ReportFact(
                        **common, fact_type="sales", metric_key=key, numeric_value=value, channel=channel,
                        unit="units" if key == "units_sold" else None, currency="USD" if key == "revenue" else None,
                        source_row=row, source_col=col, source_header=label,
                    )
                    batch["report_facts"].append(fact.model_dump(exclude={"id"}))
            row += 1
            closing = ReportFact(
                **common, fact_type="inventory", metric_key="stock_on_hand", numeric_value=stock[p.sku],
                unit="units", source_row=row, source_col=6, source_header="月末库存",
            )
            batch["report_facts"].append(closing.model_dump(exclude={"id"}))
        if lines:
            replenish(batch, catalog, rules, first, lines)
    return batch


def seed(db: Database, *, apply: bool = False) -> dict[str, list[dict]]:
    """同一合作关系的整批数据一次提交。拒绝覆盖既有报表或修补残缺批次。"""
    with db.tx() as s:
        account = s.execute(text("""
            SELECT brand_id, distributor_id, currency, ship_to_country
            FROM partnerships WHERE id = :pid FOR UPDATE
        """), {"pid": PID}).one_or_none()
        if account != (BRAND, DIST, "USD", "CN"):
            raise ValueError("请核对 Quaker × 海纳分销的合作关系、结算币种和收货国家")
        existing = set(s.scalars(text("""
            SELECT id FROM sales_reports WHERE partnership_id = :pid
            AND (period_start IS NULL OR period_start <= '2026-12-31')
            AND (period_end IS NULL OR period_end >= '2024-01-01')
        """), {"pid": PID}))
        if existing == {f"rpt-quaker-cn-{m:%Y-%m}" for m in MONTHS}:
            return {}
        if existing:
            raise ValueError("已有重叠期间的报表，未改动任何记录")

        products = s.execute(text("""
            SELECT * FROM products WHERE brand_id = :brand AND product_status = '正品'
            AND sku = ANY(:skus) AND case_pack > 0 AND case_price > 0 ORDER BY sku FOR SHARE
        """), {"brand": BRAND, "skus": list(DEMAND)})
        catalog = Catalog([Product(**p) for p in products.mappings()])
        if len(catalog.products) != len(DEMAND):
            raise ValueError("Quaker 商品、箱规或目录价缺失")
        rules = db.rules(BRAND)
        arrivals = s.execute(text("""
            SELECT substr(coalesce(to_char(e.received AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD'),
                                   o.eta_date), 1, 7) AS period, i.sku, sum(i.quantity * i.case_pack) AS units
            FROM purchase_orders o JOIN purchase_order_items i ON o.id = i.po_id
            LEFT JOIN LATERAL (
                SELECT min(created_at) AS received FROM po_events WHERE po_id = o.id AND kind = 'received'
            ) e ON true
            WHERE o.partnership_id = :pid AND o.status IN ('completed', 'awaiting_payment', 'awaiting_refund')
            GROUP BY 1, 2
        """), {"pid": PID})
        receipts = Counter({(period, sku): qty for period, sku, qty in arrivals})
        batch = simulate(catalog, rules, receipts)
        if apply:
            # 只反射本批要写的表，按外键顺序批量插入。依赖数据库约束拒绝冲突，整批回滚。
            schema = MetaData()
            schema.reflect(bind=s.connection(), only=list(batch), resolve_fks=False)
            for name, rows in batch.items():
                s.execute(schema.tables[name].insert(), rows)
        return batch


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="写入本地演示库")
    args = parser.parse_args()
    data = seed(Database(), apply=args.apply)
    if not data:
        print("36 份模拟月报已存在，未重复写入。")
    else:
        print("已写入" if args.apply else "试算，未写入", {name: len(rows) for name, rows in data.items()})
        for year in ("2024", "2025", "2026"):
            facts = [r for r in data["report_facts"] if r["period_start"].startswith(year)]
            for metric in ("units_sold", "revenue"):
                print(year, metric, round(sum(r["numeric_value"] for r in facts if r["metric_key"] == metric), 2))
