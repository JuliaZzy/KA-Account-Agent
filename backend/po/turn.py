"""采购单草稿，以及确认闸门。

合同折扣（代码）→ 抽取（模型）→ 合并 → 代码检查 → 草稿。`prepare_order` 不写会话，也不写回复。
编排器拿到草稿后再写会话。确认对着当前目录和规则重跑检查，草稿哈希必须等于签发令牌时的那个。
消费令牌、写入订单及明细、把会话指到这张订单，在同一个事务里。失败一起回滚。
同一确认令牌再试，返回已经写下的那张订单。
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from typing import Any

from ..contract import contract_discount_for_next_order
from ..contract.ingest import applicable_contract
from ..db import Database
from ..memory import prompt_context, recall, summary_block, with_memory
from ..orchestrator.status import status
from ..resilience import classify, hands_off_to_worker
from ..schemas import AgentSettings, CommercialRule, EffectiveTerms, Partnership
from ..schemas.brand import ORDER_TERMS
from .catalog import Catalog
from .check import CheckResult, run_code_check, typed_in
from .draft import build_draft, build_draft_summary, hash_draft
from .extract import extract_turn
from .resolver import resolve_references
from .rules import moq_minimum_cases
from .slots import Discount, PoSlots, merge_slots, resolve_terms
from .submit import submit_confirmed_po

# 防止长时间搁置的页面提交过期草稿。
CONFIRM_TOKEN_TTL = timedelta(hours=24)


@dataclass
class Bundle:
    partnership: Partnership
    settings: AgentSettings
    catalog: Catalog
    rules: list[CommercialRule]


def load_bundle(db: Database, partnership_id: str, user_id: str | None = None) -> Bundle:
    p = db.partnership(partnership_id)
    if not p:
        raise KeyError(f"partnership {partnership_id} not found")
    settings = db.settings(p.brand_id)
    # 长期备忘和品牌 operating_context 走同一段提示。模型可以看见，代码核价不读。
    # 必须带上这个人，漏传直接报错，不能退回该合作关系的全部备忘。
    memories = recall(db, partnership_id, user_id=user_id)
    if memories:
        settings = settings.model_copy(update={"operating_context": with_memory(settings.operating_context, memories)})
    return Bundle(partnership=p, settings=settings, catalog=Catalog(db.products(p.brand_id)), rules=db.rules(p.brand_id))


def _refresh_discount(db: Database, partnership_id: str, slots: PoSlots) -> str | None:
    """每轮和确认时重算合同档位，保留用户明确给出的折扣。"""
    if slots.discount and slots.discount.source == "customer":
        return None
    rate = contract_discount_for_next_order(db, partnership_id)
    if not rate:
        slots.discount = None
        return None
    slots.discount = Discount(
        kind="percent" if rate.percent > 0 else "none", value=rate.percent or None,
        source="contract", note=rate.note,
    )
    return rate.note


def _commercial_terms(
    db: Database, bundle: Bundle, slots: PoSlots,
) -> tuple[EffectiveTerms, dict[str, tuple[float, str]]]:
    """只把当前合作关系有效合同中的明确条款和同币种箱价带进本次校验。"""
    partner = bundle.partnership
    today = date.today()
    contract = applicable_contract(db, partner.id, today)
    citations: dict[str, str] = {}
    prices: dict[str, tuple[float, str]] = {}
    if contract:
        label = contract.title or contract.file_name or contract.id
        details = db.contract_terms(contract.id)
        for item in details.evidence:
            if item.field in ORDER_TERMS:
                location = item.section_hint or (f"第 {item.page} 页" if item.page else "")
                citations[item.field] = f"《{label}》{location} {item.quote}"
        seen = set()
        for entry in details.price_list:
            sku = entry.product_sku
            price = entry.unit_price
            if not sku or (entry.currency or "").upper() != partner.currency.upper():
                continue
            if (entry.unit or "").strip().lower() not in {"case", "per case", "箱", "每箱"}:
                continue
            if sku in seen:
                prices.pop(sku, None)
                continue
            seen.add(sku)
            if price is not None and isfinite(price) and price > 0:
                prices[sku] = (price, f"《{label}》{entry.source_clause_text or '合同价目表'}")
    terms = resolve_terms(
        slots, bundle.settings, today, ship_to_country=partner.ship_to_country,
        contract=contract, citations=citations,
    )
    return terms, prices


async def _check(
    db: Database, bundle: Bundle, slots: PoSlots, llm: Any | None, *, resolve_names: bool = True, user_text: str = "",
) -> CheckResult:
    # 确认只使用已核对的 SKU，不再调用模型。
    resolve = None
    if resolve_names:
        from .check import _resolve_lines

        named = _resolve_lines(slots, bundle.catalog, user_text)
        refs = list({line.reference for line in named if line.unresolved and line.reference})
        mapping = await resolve_references(llm, refs, bundle.catalog.resolver_rows()) if refs else {}

        def resolve(refs: list[str], found: dict[str, list[str]] = mapping) -> dict[str, list[str]]:
            del refs
            return found
    terms, prices = _commercial_terms(db, bundle, slots)
    check = run_code_check(
        terms=terms, contract_prices=prices,
        slots=slots, catalog=bundle.catalog, rules=bundle.rules,
        partnership_id=bundle.partnership.id, ship_to_country=bundle.partnership.ship_to_country, resolve=resolve,
        user_text=user_text,
    )
    # 把解析结果保留到下一轮。
    for l, li in zip(check.lines, slots.line_items, strict=True):
        if l.resolved and l.sku:
            li.sku = l.sku
            if typed_in(l.sku, user_text):
                # 点击确认时没有对话原文，用户亲自指定的 SKU 作为精确匹配依据。
                li.reference = l.sku
    return check


@dataclass
class PoPrepared:
    """草稿及确认令牌，调用方一次性写入会话。"""

    slots: PoSlots
    language: str
    stage: str
    check: CheckResult
    draft: dict[str, Any] | None
    token: str | None
    draft_hash: str | None
    expires: datetime | None
    applied: str | None
    context: str | None
    folded: int
    history: list[dict[str, str]]
    events: list[dict[str, Any]]


def _gap_detail(check: CheckResult) -> list[dict[str, Any]]:
    return [g.to_dict() for g in check.gaps] + [
        {"kind": "rule", "message": r.message, "reference": None, "candidates": []} for r in check.blocking
    ]


def _apply_minimums(current: PoSlots, catalog: Catalog) -> None:
    """仅调整上轮已经匹配且低于起订量的行，不能让模型决定新的箱数。"""
    for item in current.line_items:
        product = catalog.by_sku.get((item.sku or "").lower())
        if product and item.cases > 0:
            minimum = moq_minimum_cases(product.moq_units, product.case_pack)
            if minimum:
                item.cases = max(item.cases, minimum)


def _suggest_terms(db: Database, partnership_id: str, check: CheckResult) -> dict[str, str]:
    missing = [key for key in ORDER_TERMS if any(g.kind == f"missing_{key}" for g in check.gaps)]
    if not missing:
        return {}
    recent = db.recent_order_terms(partnership_id)
    if len(recent) < 3:
        return {}
    return {
        key: recent[0][key] for key in missing
        if recent[0][key] in ORDER_TERMS[key] and all(row[key] == recent[0][key] for row in recent)
    }


async def prepare_order(
    db: Database, llm: Any, bundle: Bundle, session: dict[str, Any], message: str, images: list[str] | None = None,
    run_id: str | None = None, step_id: str | None = None,
) -> PoPrepared:
    """提取本轮槽位并核价，回复及会话保存交给编排器。"""
    images = images or []
    current = PoSlots(**session["slots"]) if session.get("slots") else PoSlots()
    history: list[dict[str, str]] = list(session.get("history") or [])
    events: list[dict[str, Any]] = []

    applied = _refresh_discount(db, bundle.partnership.id, current)
    events.append(status("po-extract", "抽取", "正在把这句话填进订单", state="running"))
    folded = int(session.get("folded_through") or 0)
    context = prompt_context(bundle.settings.operating_context, summary_block(session.get("summary"))) or None
    try:
        ex = await extract_turn(
            llm, manifest=bundle.catalog.manifest(), current=current, history=history, message=message,
            images=images, operating_context=context, contract_discount=applied, folded_through=folded,
            db=db, run_id=run_id, step_id=step_id,
        )
        if ex.accept_moq and current.line_items:
            _apply_minimums(current, bundle.catalog)
            ex.slots.line_items = current.line_items
        slots, language = merge_slots(current, ex.slots), ex.reply_language
        events.append(status("po-extract", "抽取", "订单字段已填上", state="done"))
    except Exception as err:
        if hands_off_to_worker(classify(err)):
            raise
        events.append({"type": "warning", "message": f"extraction failed: {err}"})
        events.append(status("po-extract", "抽取", "没读出来，沿用已有订单", state="done"))
        slots, language = current, "English"

    events.append(status("po-check", "核对", "正在算价格、起订量和规则", state="running"))
    said = "\n".join([message, *(str(m.get("content") or "") for m in history if m.get("role") == "user")])
    check = await _check(db, bundle, slots, llm, user_text=said)
    slots.proposals = _suggest_terms(db, bundle.partnership.id, check)
    stage = "confirm" if check.ready else "gathering"
    events.append(status("po-check", "核对", "可以确认" if stage == "confirm" else "还有缺项", state="done"))
    draft = build_draft(slots, check, bundle.partnership.currency, bundle.settings)

    if draft:
        draft["gaps"] = _gap_detail(check)
        draft["proposals"] = slots.proposals
    # 只有核对通过的草稿才签发确认令牌。
    token = draft_hash = expires = None
    if stage == "confirm" and draft:
        token, draft_hash = secrets.token_urlsafe(32), hash_draft(draft)
        expires = datetime.now(UTC) + CONFIRM_TOKEN_TTL
    return PoPrepared(
        slots=slots, language=language, stage=stage, check=check, draft=draft,
        token=token, draft_hash=draft_hash, expires=expires, applied=applied,
        context=context, folded=folded, history=history, events=events,
    )


def order_result(prepared: PoPrepared, bundle: Bundle, *, clear_po: bool = False) -> dict[str, Any]:
    """供编排器保存的本轮采购结果。"""
    check = prepared.check
    expires = prepared.expires.isoformat() if prepared.expires else None
    return {
        "slots": prepared.slots.model_dump(),
        "stage": prepared.stage,
        "draft": prepared.draft,
        "moq_total_cases": sum(max(line.cases, line.moq_cases or 0) for line in check.lines)
        if check.gaps and all(g.kind == "below_moq" for g in check.gaps) else None,
        "summary": build_draft_summary(prepared.draft, check),
        "submitted": False,
        "confirm_token": prepared.token,
        "confirm_hash": prepared.draft_hash,
        "confirm_expires_at": expires,
        "gaps": check.gap_messages,
        "gaps_detail": _gap_detail(check),
        "advisories": [rule.message for rule in check.advisory],
        "clear_po": clear_po,
    }


def _placed(po: Any) -> dict[str, Any]:
    """已经落下的订单。调用方据此展示，不再建第二张。"""
    if po is None:
        return {"state": "done", "po_number": None, "replayed": True}
    return {
        "state": "done", "replayed": True, "po_id": po.id, "po_number": po.po_number,
        "total": po.total_amount, "currency": po.currency,
    }


async def confirm_order(db: Database, bundle: Bundle, session: dict[str, Any], token: str) -> dict[str, Any]:
    """确认闸门。返回 submitted、done、used、expired 或 changed。"""
    if session.get("stage") == "submitted":
        po = db.po(session["po_id"]) if session.get("po_id") else None
        return _placed(po)
    stored = session.get("confirm_token")
    if not stored or stored != token:
        # 传来的会话可能还停在确认前，库里这张令牌已经有订单。
        found = db.order_for_confirm(session["id"], token)
        return _placed(found) if found is not None else {"state": "used"}
    if not session.get("confirm_expires_at") or session["confirm_expires_at"] < datetime.now(UTC):
        return {"state": "expired"}

    # 用当前目录和规则重算。不再调模型：槽位在对话里已经定了，点击时再抽取会让模型改掉人已经看过的单。
    slots = PoSlots(**session["slots"])
    _refresh_discount(db, bundle.partnership.id, slots)
    check = await _check(db, bundle, slots, None, resolve_names=False)
    draft = build_draft(slots, check, bundle.partnership.currency, bundle.settings)
    if not draft or not check.ready or hash_draft(draft) != session.get("confirm_hash"):
        if not db.cancel_confirm_token(session["id"], token):
            found = db.order_for_confirm(session["id"], token)
            if found is not None:
                return _placed(found)
        if draft:
            draft["gaps"] = _gap_detail(check)
        return {"state": "changed", "draft": draft, "gaps": check.gap_messages}

    # 锁住会话后，消费令牌、写订单和明细、关联会话一次提交。另一下点到已有订单。
    written = submit_confirmed_po(
        db, session_id=session["id"], confirm_token=token, partnership=bundle.partnership,
        settings=bundle.settings, slots=slots, check=check,
    )
    if written is None:
        found = db.order_for_confirm(session["id"], token)
        return _placed(found) if found is not None else {"state": "used"}
    result, created = written
    body = {
        "po_id": result.po_id, "po_number": result.po_number, "total": result.total,
        "currency": result.currency, "advisories": [r.message for r in result.advisory], "draft": draft,
    }
    if created:
        return {"state": "submitted", **body}
    return {"state": "done", "replayed": True, **body}
