"""会话保留用户已明确的槽位。每次核对时重新读取适用条款，避免把自动预填误记为用户选择。"""

from __future__ import annotations

from datetime import date, timedelta

from ..schemas import (
    INCOTERMS_VALUES,
    PAYMENT_TERMS_VALUES,
    SHIPPING_METHOD_VALUES,
    AgentSettings,
    Contract,
    Discount,
    EffectiveTerms,
    LineItemSlot,
    PoSlots,
)
from ..schemas.brand import ORDER_TERMS


def empty_slots() -> PoSlots:
    return PoSlots()


def merge_slots(prev: PoSlots, nxt: PoSlots) -> PoSlots:
    """省略的标量沿用之前的答复，商品列表由抽取返回完整版本。"""
    return PoSlots(
        line_items=nxt.line_items,
        ship_to_country=nxt.ship_to_country or prev.ship_to_country,
        evidence={**prev.evidence, **nxt.evidence},
        payment_terms=nxt.payment_terms if nxt.payment_terms is not None else prev.payment_terms,
        incoterms=nxt.incoterms if nxt.incoterms is not None else prev.incoterms,
        shipping_method=nxt.shipping_method if nxt.shipping_method is not None else prev.shipping_method,
        eta_date=nxt.eta_date if nxt.eta_date is not None else prev.eta_date,
        discount=_merge_discount(prev.discount, nxt.discount),
        notes=nxt.notes if nxt.notes is not None else prev.notes,
    )


def _merge_discount(prev: Discount | None, nxt: Discount | None) -> Discount | None:
    """复述合同折扣时保留合同来源。"""
    if nxt is None:
        return prev
    if prev is not None and prev.source == "contract" and (nxt.kind, nxt.value) == (prev.kind, prev.value):
        return prev
    return nxt


TERM_NAMES = {
    "payment_terms": "付款条件",
    "incoterms": "国际贸易术语",
    "shipping_method": "运输方式",
}


def resolve_terms(
    slots: PoSlots, settings: AgentSettings, today: date | None = None, *,
    ship_to_country: str | None = None, contract: Contract | None = None,
    citations: dict[str, str] | None = None,
) -> EffectiveTerms:
    """品牌设置仅补缺。客户要求和有效合同冲突时，保留双方信息供核对。"""
    terms = EffectiveTerms(
        requested_date=slots.eta_date, discount=slots.discount, notes=slots.notes,
        ship_to_country=ship_to_country or slots.ship_to_country, evidence=slots.evidence.copy(),
        sources={"currency": "partnership"},
    )
    if terms.ship_to_country:
        terms.sources["ship_to_country"] = "partnership" if ship_to_country else "customer"
    if ship_to_country and slots.ship_to_country and slots.ship_to_country != ship_to_country:
        terms.conflicts.append(f"收货国家与当前合作关系（{ship_to_country}）不一致，请核对。")
    if terms.requested_date:
        terms.sources["requested_date"] = "customer"
    if terms.notes:
        terms.sources["notes"] = "customer"
    if terms.discount:
        terms.sources["discount"] = terms.discount.source or "customer"
        if terms.discount.note:
            terms.evidence["discount"] = terms.discount.note
    for key, allowed in ORDER_TERMS.items():
        stated = enum_or_none(getattr(slots, key), allowed)
        agreed = getattr(contract, key) if contract else None
        value = stated or agreed or getattr(settings, key)
        if not value:
            continue
        setattr(terms, key, value)
        if agreed and agreed != stated and stated:
            terms.conflicts.append(f"{TERM_NAMES[key]}要求 {stated}，合同约定 {agreed}，请核对。")
        if agreed and value == agreed:
            terms.sources[key] = "contract"
            terms.evidence[key] = (citations or {}).get(key, "")
        else:
            terms.sources[key] = "customer" if stated else "brand_settings"
    # 配置的履约周期只适用于对应运输方式，用户换运输方式后不能照搬。
    if (settings.eta_days is not None and settings.eta_days >= 0 and terms.shipping_method
            and settings.shipping_method in (None, terms.shipping_method)):
        anchor = today or date.today()
        terms.eta_date = (anchor + timedelta(days=settings.eta_days)).isoformat()
        terms.sources["eta_date"] = "calculated"
        terms.evidence["eta_date"] = f"按品牌配置，从 {anchor} 起算 {settings.eta_days} 天"
    return terms


def enum_or_none(value: object, allowed: tuple[str, ...]) -> str | None:
    s = value.strip() if isinstance(value, str) else ""
    return s if s in allowed else None


__all__ = [
    "INCOTERMS_VALUES",
    "PAYMENT_TERMS_VALUES",
    "SHIPPING_METHOD_VALUES",
    "Discount",
    "EffectiveTerms",
    "LineItemSlot",
    "PoSlots",
    "empty_slots",
    "enum_or_none",
    "merge_slots",
    "resolve_terms",
]
