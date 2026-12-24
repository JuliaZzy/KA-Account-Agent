"""草稿采购单，由代码生成——绝不由模型生成。

一个构造函数，三个必须完全一致的使用者：聊天界面的草稿表、回复模型读到的摘要，
以及 `hash_draft`，确认令牌绑定的指纹。哈希的全部职责是证明「正在提交的订单就是用户看过的那张」，
如果页面渲染的是一个对象、哈希覆盖的是另一个，这个证明就一文不值。
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import Any

from ..schemas import PAYMENT_TERMS_LABELS, AgentSettings
from .check import CheckResult
from .slots import PoSlots, resolve_terms


def build_draft(slots: PoSlots, check: CheckResult, currency: str, settings: AgentSettings, today: date | None = None) -> dict[str, Any] | None:
    """有商品就展示草稿，未确认的条款和应付总额保留空值。"""
    if not check.lines:
        return None
    s = check.terms or resolve_terms(slots, settings, today)
    discount_amount = 0.0 if s.discount else None
    if s.discount and s.discount.kind == "amount":
        discount_amount = float(s.discount.value or 0)
    elif s.discount and s.discount.kind == "percent":
        discount_amount = round(check.subtotal * float(s.discount.value or 0) / 100, 2)
    return {
        "currency": currency,
        "sources": s.sources,
        "evidence": s.evidence,
        "ship_to_country": s.ship_to_country,
        "requested_date": s.requested_date,
        "conflicts": s.conflicts,
        "lines": [
            {
                "sku": l.sku, "reference": l.reference, "name": l.product_name, "cases": l.cases,
                "price_source": "contract" if l.price_evidence else "catalog" if l.case_price is not None else None,
                "price_evidence": l.price_evidence,
                "case_price": l.case_price, "line_total": l.line_total,
                "unresolved": l.unresolved, "ambiguous": l.ambiguous, "candidates": l.candidates,
                "below_moq": l.below_moq, "missing_price": l.missing_price, "moq_cases": l.moq_cases,
                "cases_per_layer": l.cases_per_layer, "partial_layer": l.partial_layer, "cases_to_full_layer": l.cases_to_full_layer,
            }
            for l in check.lines
        ],
        "subtotal": check.subtotal,
        "discount": s.discount.model_dump() if s.discount else None,
        "discount_amount": discount_amount,
        "total": round(check.subtotal - discount_amount, 2) if discount_amount is not None else None,
        "payment_terms": s.payment_terms,
        "incoterms": s.incoterms,
        "shipping_method": s.shipping_method,
        "eta_date": s.eta_date,
        "notes": s.notes,
    }


def build_draft_summary(draft: dict[str, Any] | None, check: CheckResult) -> str:
    """直接复用用户看到的草稿，避免复算交期或把未定折扣描述为零。"""
    if not draft:
        return "还没有"
    parts = []
    for l in check.lines:
        who = (
            f"{l.reference}（有多个匹配，需要挑选）" if l.ambiguous
            else f"{l.reference}（没找到）" if l.unresolved
            else l.product_name
        )
        flag = f"（低于起订量 {l.moq_cases} 箱）" if l.below_moq else "（没有价格）" if l.missing_price else ""
        quantity = f"{l.cases} 箱" if l.cases else "箱数待确认"
        parts.append(f"{quantity} {who}{flag}")
    cur = draft["currency"]
    money = f"折前小计 {cur} {check.subtotal:,.2f}"
    if draft["total"] is not None:
        money += f"，合计 {cur} {draft['total']:,.2f}"
    details = [f"付款条件：{PAYMENT_TERMS_LABELS.get(draft['payment_terms'], '待确认')}"]
    for key, label in (("incoterms", "贸易术语"), ("shipping_method", "运输方式"),
                       ("requested_date", "期望到货日"), ("eta_date", "预计到货日")):
        if draft[key]:
            details.append(f"{label}：{draft[key]}")
    return f"{'、'.join(parts)}。{'，'.join(details)}。{money}。"


def hash_draft(draft: dict[str, Any]) -> str:
    """确认指纹覆盖实际下单的金额和条款，排除不影响订单的展示提示。"""
    material = {
        "currency": draft["currency"],
        "lines": [
            {"sku": l["sku"], "cases": l["cases"], "case_price": l["case_price"], "line_total": l["line_total"]}
            for l in draft["lines"]
        ],
        "subtotal": draft["subtotal"],
        "discount_amount": draft["discount_amount"],
        "total": draft["total"],
        "payment_terms": draft["payment_terms"],
        "incoterms": draft["incoterms"],
        "shipping_method": draft["shipping_method"],
        "eta_date": draft["eta_date"],
        "requested_date": draft["requested_date"],
        "ship_to_country": draft["ship_to_country"],
        "discount": draft["discount"],
        "notes": draft["notes"],
    }
    return hashlib.sha256(json.dumps(material, sort_keys=False, separators=(",", ":")).encode("utf-8")).hexdigest()
