"""确认之后建单并提交。这条路径不再调模型。

通过的代码检查给出已解析的行和要存下的规则快照。从确认闸门来的单，令牌、订单、明细和会话
在同一个事务里提交。
"""

from __future__ import annotations

import random
import string
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from ..db import Database
from ..schemas import AgentSettings, Partnership, PurchaseOrder
from .check import CheckResult
from .draft import build_draft
from .rules import RuleResult
from .slots import PoSlots


@dataclass
class SubmitResult:
    po_id: str
    po_number: str
    total: float
    currency: str
    advisory: list[RuleResult]


def generate_po_number(today: date | None = None) -> str:
    d = (today or date.today()).strftime("%Y%m%d")
    tail = "".join(random.choices(string.ascii_uppercase + string.digits, k=5))
    return f"PO-{d}-{tail}"


def create_and_submit_po(
    db: Database,
    *,
    partnership: Partnership,
    settings: AgentSettings,
    slots: PoSlots,
    check: CheckResult,
    today: date | None = None,
) -> SubmitResult:
    po, items, snapshot, event = _assemble(
        partnership=partnership, settings=settings, slots=slots, check=check, today=today,
    )
    db.insert_po(po, items, snapshot)
    db.add_po_event(po.id, "submitted", event)
    return SubmitResult(po_id=po.id, po_number=po.po_number, total=po.total_amount, currency=po.currency, advisory=check.advisory)


def submit_confirmed_po(
    db: Database,
    *,
    session_id: str,
    confirm_token: str,
    partnership: Partnership,
    settings: AgentSettings,
    slots: PoSlots,
    check: CheckResult,
    today: date | None = None,
) -> tuple[SubmitResult, bool] | None:
    """和会话上的确认令牌一起提交。返回 (结果, 是否本次新建)；令牌对不上时返回 None。"""
    po, items, snapshot, event = _assemble(
        partnership=partnership, settings=settings, slots=slots, check=check, today=today,
    )
    written = db.commit_confirmed_order(
        session_id=session_id, confirm_token=confirm_token, po=po, items=items,
        rule_snapshot=snapshot, event=event,
    )
    if written is None:
        return None
    stored, created = written
    return SubmitResult(
        po_id=stored.id, po_number=stored.po_number, total=stored.total_amount,
        currency=stored.currency, advisory=check.advisory,
    ), created


def _assemble(
    *,
    partnership: Partnership,
    settings: AgentSettings,
    slots: PoSlots,
    check: CheckResult,
    today: date | None,
) -> tuple[PurchaseOrder, list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    draft = build_draft(slots, check, partnership.currency, settings, today)
    if not check.ready or not draft or draft["conflicts"] or draft["total"] is None:
        raise ValueError("采购单还没有通过校验")
    if not all(draft[key] for key in ("payment_terms", "incoterms", "shipping_method")):
        raise ValueError("采购条款尚未确认")
    if not (draft["requested_date"] or draft["eta_date"]):
        raise ValueError("到货日期尚未确认")
    country = draft["ship_to_country"] or partnership.ship_to_country
    if not country:
        raise ValueError("收货国家尚未确认")
    discount_pct = draft["discount"]["value"] if draft["discount"]["kind"] == "percent" else None
    total = draft["total"]
    po_id = f"po_{datetime.now(UTC).strftime('%Y%m%d%H%M%S%f')}{''.join(random.choices(string.ascii_lowercase, k=4))}"
    po = PurchaseOrder(
        id=po_id, po_number=generate_po_number(today),
        brand_id=partnership.brand_id, distributor_id=partnership.distributor_id, partnership_id=partnership.id,
        status="submitted", currency=partnership.currency,
        payment_terms=draft["payment_terms"], incoterms=draft["incoterms"], shipping_method=draft["shipping_method"],
        requested_date=draft["requested_date"], eta_date=draft["eta_date"], ship_to_country=country, notes=draft["notes"],
        discount_amount=draft["discount_amount"] or None, discount_percentage=discount_pct,
        subtotal_amount=check.subtotal, total_amount=total,
        submitted_at=datetime.now(UTC), submit_cycle_version=1,
    )
    # 只留下已经解析、有价格、箱数大于 0 的行。代码检查保证了这些。
    items = [
        {"product_id": l.product_id, "sku": l.sku, "product_name": l.product_name, "quantity": l.cases,
         "case_price": l.case_price, "line_total": l.line_total, "case_pack": l.case_pack}
        for l in check.lines if l.resolved and l.cases > 0 and l.case_price is not None
    ]
    event = {
        "total": total, "currency": po.currency, "sources": draft["sources"], "evidence": draft["evidence"],
        "prices": {line["sku"]: line["price_evidence"] or line["price_source"] for line in draft["lines"]},
    }
    return po, items, [r.to_dict() for r in check.rule_results], event
