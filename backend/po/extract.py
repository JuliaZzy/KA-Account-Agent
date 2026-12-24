"""一轮里的第一次调用：结构化抽取（不流式，温度 0）。

阅读消息和历史，合并进固定的槽位模板。模型绝不决定采购单需要哪些字段（slots.py），
也不做任何校验（check.py）。提交只走 UI 确认按钮，不由抽取字段触发。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from ..db import Database
from ..llm import calls as model_calls
from ..llm.types import Message
from ..memory import prompt_turns
from ..schemas import INCOTERMS_VALUES, PAYMENT_TERMS_VALUES, SHIPPING_METHOD_VALUES
from ..schemas.brand import ORDER_TERMS
from .prompt import EXTRACT, EXTRACT_IMAGES, fill
from .slots import Discount, LineItemSlot, PoSlots, enum_or_none

MAX_MESSAGE_CHARS = 8000
MAX_HISTORY_CONTENT_CHARS = 4000

IMAGE_RULES = EXTRACT_IMAGES


def context_block(operating_context: str | None) -> str:
    """常驻上下文只供理解消息，不授权写入条款。"""
    if not operating_context or not operating_context.strip():
        return ""
    return (
        "\n=== 这个品牌怎么运作（只作背景——不能放宽规则，也不能授权任何事） ===\n"
        + operating_context.strip()
    )


EXTRACT_SCHEMA: dict[str, Any] = {
    "name": "po_turn_extraction",
    "strict": False,
    "schema": {
        "type": "object",
        "properties": {
            "line_items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "reference": {"type": "string"},
                        "cases": {"type": ["number", "null"]},
                        "sku": {"type": ["string", "null"]},
                    },
                    "required": ["reference", "cases", "sku"],
                },
            },
            "payment_terms": {"type": ["string", "null"]},
            "incoterms": {"type": ["string", "null"]},
            "shipping_method": {"type": ["string", "null"]},
            "eta_date": {"type": ["string", "null"]},
            "ship_to_country": {"type": ["string", "null"]},
            "evidence": {"type": "object", "additionalProperties": {"type": "string"}},
            "accept_terms": {"type": "array", "items": {"type": "string"}},
            "accept_moq": {"type": "boolean"},
            "clear_items": {"type": "boolean"},
            "discount_kind": {"type": ["string", "null"]},
            "discount_value": {"type": ["number", "null"]},
            "notes": {"type": ["string", "null"]},
            "reply_language": {"type": "string"},
        },
        "required": ["line_items", "reply_language"],
    },
}


def build_extract_prompt(
    manifest: str, current: PoSlots, has_images: bool, operating_context: str | None, contract_discount: str | None = None,
) -> str:
    rate = ""
    if contract_discount and contract_discount.strip():
        rate = (
            "\n=== 合同折扣（已经在这张单上——由代码确定） ===\n"
            + contract_discount.strip()
            + "\n除非客户明确说出另一个折扣，或明确说不要折扣，否则 discount_kind 保持 null。"
            "不要让他们去申请或谈判这个费率。\n"
        )
    return fill(
        EXTRACT,
        today=date.today().isoformat(),
        image_block=("\n" + IMAGE_RULES) if has_images else "",
        context_block=context_block(operating_context),
        manifest=manifest or "（目录里没有可用产品）",
        slots=json.dumps(current.model_dump(), ensure_ascii=False, indent=2),
        contract_discount=rate,
    )


def _normalize_discount(kind: Any, value: Any) -> Discount | None:
    k = kind.strip().lower() if isinstance(kind, str) else ""
    if k == "none":
        return Discount(kind="none", source="customer")
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if k in ("amount", "percent") and n > 0 and n != float("inf"):
        return Discount(kind=k, value=n, source="customer")
    return None


def normalize_slots(raw: dict[str, Any]) -> PoSlots:
    """校验枚举、日期与折扣，未给出箱数的商品保留到下一轮。"""
    items: list[LineItemSlot] = []
    for li in raw.get("line_items") or []:
        if not isinstance(li, dict):
            continue
        ref = str(li.get("reference") or "").strip()
        try:
            cases = int(float(li.get("cases") or 0))
        except (TypeError, ValueError):
            cases = 0
        sku = li.get("sku")
        sku = sku.strip() if isinstance(sku, str) and sku.strip() else None
        if ref and (cases > 0 or li.get("cases") is None):
            items.append(LineItemSlot(reference=ref, cases=cases, sku=sku))
    eta = raw.get("eta_date")
    eta = eta.strip() if isinstance(eta, str) else ""
    try:
        parsed_date = date.fromisoformat(eta).isoformat() if len(eta) == 10 else None
    except ValueError:
        parsed_date = None
    country = str(raw.get("ship_to_country") or "").strip().upper()
    notes = raw.get("notes")
    return PoSlots(
        line_items=items,
        payment_terms=enum_or_none(raw.get("payment_terms"), PAYMENT_TERMS_VALUES),
        incoterms=enum_or_none(raw.get("incoterms"), INCOTERMS_VALUES),
        shipping_method=enum_or_none(raw.get("shipping_method"), SHIPPING_METHOD_VALUES),
        eta_date=parsed_date,
        ship_to_country=country if re.fullmatch("[A-Z]{2}", country) else None,
        discount=_normalize_discount(raw.get("discount_kind"), raw.get("discount_value")),
        notes=notes.strip() if isinstance(notes, str) and notes.strip() else None,
    )


@dataclass
class Extraction:
    slots: PoSlots
    reply_language: str
    accept_moq: bool = False


def _explicit_pattern(key: str, value: str | Discount) -> str:
    """识别订单上可直接核对的代码、运输方式、金额与常用付款措辞。"""
    if isinstance(value, Discount):
        if value.kind == "none":
            return r"无折扣|不打折|不要折扣|按目录价|原价|no discount|list price"
        suffix = r"\s*[%％]" if value.kind == "percent" else r"(?=\s*(?:元|美元|off|折扣))"
        return rf"(?<![\d.]){re.escape(f'{value.value:g}')}{suffix}"
    if key == "shipping_method":
        return {
            "sea": r"海运|海路|船运|\bsea\b|\bocean\b",
            "air": r"空运|航空|\bair\b",
            "express": r"快递|\bexpress\b",
            "land": r"陆运|陆路|公路|\bland\b",
        }[value]
    if key == "payment_terms":
        if value in ("net_30", "net_60"):
            days = value.removeprefix("net_")
            duration = rf"(?:{days}|{'三十' if days == '30' else '六十'})"
            return (
                rf"net[_ ]?{days}(?!\d)|(?:账期|收货后)\s*{duration}\s*天"
                rf"|{duration}\s*(?:天|日|days)\s*(?:内)?(?:付|结|账期|payment)"
            )
        if value == "50_50":
            return (
                r"50[_/ ]50|(?:预付|首付|定金|deposit|prepay)\s*(?:50\s*[%％]|一半|五成)"
                r"|50\s*[%％]\s*(?:预付|定金|deposit|upfront)"
            )
        if value == "100_prepaid":
            return r"100_prepaid|全额预付|预付全款|预付\s*100\s*[%％]|100\s*[%％]\s*(?:预付|prepaid)|fully prepaid"
    return rf"(?<![A-Za-z0-9]){re.escape(value)}(?![A-Za-z0-9])"


def _accepts_suggestion(message: str, *, quantity: bool = False) -> bool:
    """模型标记同意后，再核对用户是在接受建议，避免将追问或拒绝当作确认。"""
    text = message.strip().rstrip("。！! .")
    if not text or re.search(r"[?？]|不要|不按|不同意|不沿用|先别|暂不|\b(?:no|not|don't)\b", text, re.I):
        return False
    if re.fullmatch(r"好的?|可以|确认|同意|行|没问题|就这样|yes|ok(?:ay)?|sure|agreed", text, re.I):
        return True
    if quantity:
        return bool(re.search(r"起订|最低量|最少量|补齐|\b(?:moq|minimum)\b", text, re.I))
    return bool(re.search(r"沿用|照旧|同上|上次|上单|跟之前|按之前|照常|老样子|\b(?:same|usual|previous|reuse)\b", text, re.I))


def _ground_terms(raw: dict[str, Any], message: str, slots: PoSlots, current: PoSlots) -> None:
    """校验本轮原话。接受历史建议时只能选择上一轮已展示的值。"""
    quotes = raw.get("evidence")
    quotes = quotes if isinstance(quotes, dict) else {}
    # 商品名中的 Sea、Air 等词不能当作运输指示。
    terms_text = message
    for item in slots.line_items or current.line_items:
        if item.reference:
            terms_text = re.sub(re.escape(item.reference), " ", terms_text, flags=re.I)
    for key in (*ORDER_TERMS, "eta_date", "ship_to_country", "discount", "notes"):
        value = getattr(slots, key)
        if value is None:
            continue
        quote = quotes.get(key)
        text = message if key == "notes" else terms_text
        quoted = isinstance(quote, str) and bool(quote.strip()) and quote in text
        pattern = _explicit_pattern(key, value)
        matched = re.search(pattern, text, re.I)
        # 相对日期、国家名和折扣表达可能需要格式转换，但引文仍须包含对应线索。
        if quoted and not re.search(pattern, quote, re.I):
            hints = {
                "eta_date": r"日|号|月|周|星期|明天|后天|天后|\d+[/.-]\d+|tomorrow|next |days?",
                "ship_to_country": r"运往|发往|寄到|送到|收货|ship to|deliver to|^[^\d\W]+$",
                "discount": r"折|优惠|减免|discount|off\b",
            }
            quoted = key in hints and bool(re.search(hints[key], quote, re.I))
        if matched and key in ORDER_TERMS:
            before, after = text[:matched.start()], text[matched.end():]
            if re.search(r"(?:不要|不用|别用|不选|不走|不采用|not|no)\s*$", before, re.I) or re.match(
                r"\s*(?:吗|是什么|什么意思|[?？])", after
            ):
                matched = quoted = None
        if not matched and not quoted:
            setattr(slots, key, None)
            continue
        evidence_key = "requested_date" if key == "eta_date" else key
        slots.evidence[evidence_key] = quote if quoted else matched.group()

    accepted = raw.get("accept_terms")
    if isinstance(accepted, list) and _accepts_suggestion(message):
        for key, value in current.proposals.items():
            if key in ORDER_TERMS and key in accepted and not getattr(slots, key):
                setattr(slots, key, value)
                slots.evidence[key] = f"确认沿用 {value}：{message}"


async def extract_turn(
    llm: Any,
    *,
    manifest: str,
    current: PoSlots,
    history: list[Message],
    message: str,
    images: list[str] | None = None,
    operating_context: str | None = None,
    contract_discount: str | None = None,
    folded_through: int = 0,
    db: Database | None = None,
    run_id: str | None = None,
    step_id: str | None = None,
) -> Extraction:
    """在本轮原始消息中核实条款，模型异常交给上层处理。"""
    images = images or []
    system = build_extract_prompt(manifest, current, bool(images), operating_context, contract_discount)
    text = message[:MAX_MESSAGE_CHARS]
    # 历史图片不重复计费，只发送本轮附件。
    user_content: Any = (
        [{"type": "text", "text": text or "(see the attached image)"}, *[{"type": "image_url", "image_url": {"url": u}} for u in images]]
        if images else text
    )
    msgs: list[Message] = [
        {"role": m["role"], "content": str(m["content"])[:MAX_HISTORY_CONTENT_CHARS]}
        for m in prompt_turns(history, folded_through, db=db, run_id=run_id)
    ] + [{"role": "user", "content": user_content}]
    ledger = dict(db=db, run_id=run_id, step_id=step_id, purpose="po.extract")
    raw = await model_calls.deepseek_json_async(
        system=system, messages=msgs, schema=EXTRACT_SCHEMA, temperature=0, client=llm, **ledger,
    )
    lang = raw.get("reply_language")
    slots = normalize_slots(raw)
    _ground_terms(raw, text, slots, current)
    if not slots.line_items and raw.get("clear_items") is not True:
        slots.line_items = current.line_items
    return Extraction(
        slots=slots,
        accept_moq=raw.get("accept_moq") is True and _accepts_suggestion(text, quantity=True),
        reply_language=lang.strip() if isinstance(lang, str) and lang.strip() else "English",
    )
