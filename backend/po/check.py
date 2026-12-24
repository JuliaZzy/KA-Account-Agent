"""采购单代理的确定性「代码检查」闸门。

模型只把对话抽进槽位（每一行是产品说法加箱数）；这里把说法解析到目录产品，并决定这张订单是否足够
做成一张有效、符合规则的采购单——由代码决定，不是模型。它：
  1. 把每一行的说法对上目录（搜索加消歧：精确 SKU、一个模糊匹配、多个匹配就问、没有就问），
  2. 给每一行计价并执行起订量（件换算成箱），
  3. 跑提交路径依赖的同一套商业规则，所以检查通过就意味着提交不会被拒。

`ready` 是模型一轮和一张真采购单之间唯一的那道门。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..resilience import classify, hands_off_to_worker
from ..schemas import AgentSettings, CommercialRule, EffectiveTerms, Product
from .catalog import Catalog
from .rules import EvalItem, POContext, RuleResult, evaluate_rules, moq_minimum_cases
from .slots import TERM_NAMES, PoSlots, resolve_terms

# 限制误填的超大箱数，品牌商业上限另由规则决定。
MAX_CASES_PER_LINE = 100_000

Resolver = Callable[[list[str]], dict[str, list[str]]]


@dataclass
class ResolvedLine:
    reference: str
    sku: str | None
    cases: int
    product_id: str | None = None
    product_name: str = ""
    case_pack: int | None = None
    case_price: float | None = None
    line_total: float | None = None
    moq_cases: int | None = None
    cases_per_layer: int | None = None
    partial_layer: bool = False
    cases_to_full_layer: int | None = None
    unresolved: bool = False
    ambiguous: bool = False
    candidates: list[dict[str, str]] = field(default_factory=list)
    below_moq: bool = False
    missing_price: bool = False
    price_evidence: str | None = None

    @property
    def resolved(self) -> bool:
        return self.product_id is not None


@dataclass
class Gap:
    kind: str
    message: str
    reference: str | None = None
    candidates: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "message": self.message, "reference": self.reference, "candidates": self.candidates}


@dataclass
class CheckResult:
    lines: list[ResolvedLine]
    subtotal: float
    gaps: list[Gap]
    blocking: list[RuleResult]
    advisory: list[RuleResult]
    rule_results: list[RuleResult]
    ready: bool
    terms: EffectiveTerms | None = None

    @property
    def gap_messages(self) -> list[str]:
        return [g.message for g in self.gaps] + [r.message for r in self.blocking]


# 目录搜索

def _haystack(p: Product) -> str:
    return " ".join(
        x for x in (
            p.product_name_en, p.product_name_native, p.sku, p.category, p.subcategory, p.variant, p.form,
            p.unit_size, p.net_content, p.description_en,
        ) if x
    ).lower()


_SPLIT = re.compile(r"[\s,/、，。]+")


def search_catalog(reference: str, catalog: Catalog) -> tuple[list[Product], bool]:
    """优先精确 SKU 和完整品名，最高分并列则交给用户选择。"""
    q = (reference or "").strip().lower()
    if not q:
        return [], False
    if q in catalog.by_sku:
        return [catalog.by_sku[q]], True

    # 消歧按钮回传完整品名，不能再让同前缀的商品与它并列。
    exact_name = [
        p for p in catalog.products
        if (p.product_name_en or "").strip().lower() == q or (p.product_name_native or "").strip().lower() == q
    ]
    if len(exact_name) == 1:
        return exact_name, True

    # 整句子串支持中文，英文另计单词重合。其余匹配交给语义解析。
    tokens = [t for t in _SPLIT.split(q) if len(t) >= 2]
    scored: list[tuple[int, Product]] = []
    for p in catalog.products:
        hay = _haystack(p)
        score = 0
        if len(q) >= 2 and q in hay:
            score += 2
        score += sum(1 for t in tokens if t in hay)
        if score > 0:
            scored.append((score, p))
    if not scored:
        return [], False
    top = max(s for s, _ in scored)
    return [p for s, p in scored if s == top][:6], False


# 匹配与核价

def _priced(p: Product, cases: int, reference: str, slot_sku: str | None) -> ResolvedLine:
    moq_cases = moq_minimum_cases(p.moq_units, p.case_pack)
    cpl = p.cases_per_layer if p.cases_per_layer and p.cases_per_layer > 0 else None
    partial = cpl is not None and cases > 0 and cases % cpl != 0
    to_full = (-(-cases // cpl) * cpl - cases) if partial and cpl else None
    return ResolvedLine(
        reference=reference, sku=p.sku or slot_sku, cases=cases, product_id=p.id,
        product_name=p.display_name, case_pack=p.case_pack, case_price=p.case_price,
        line_total=round(p.case_price * cases, 2) if p.case_price is not None else None,
        moq_cases=moq_cases, cases_per_layer=cpl, partial_layer=partial, cases_to_full_layer=to_full,
        below_moq=moq_cases is not None and cases > 0 and cases < moq_cases,
        # 赠品、样品和停产品允许缺价。
        missing_price=p.case_price is None and p.product_status == "正品",
    )


def _candidates(ps: list[Product]) -> list[dict[str, str]]:
    return [{"sku": p.sku, "name": p.display_name} for p in ps]


def typed_in(sku: str | None, user_text: str) -> bool:
    """只认用户亲自写出的完整 SKU。"""
    if not sku or not user_text:
        return False
    return re.search(rf"(?<![A-Za-z0-9-]){re.escape(sku)}(?![A-Za-z0-9-])", user_text, re.I) is not None


def _resolve_lines(slots: PoSlots, catalog: Catalog, user_text: str = "") -> list[ResolvedLine]:
    out: list[ResolvedLine] = []
    for li in slots.line_items:
        cases = max(0, int(li.cases or 0))
        matches, exact = search_catalog(li.reference, catalog)
        # 用户明确指定的商品优先，模型猜出的 SKU 不能用来消歧。
        known = catalog.by_sku.get(li.sku.lower()) if li.sku else None
        if exact:
            out.append(_priced(matches[0], cases, li.reference, li.sku))
        elif known and typed_in(known.sku, user_text):
            # 用户自己输入的 SKU 可以直接消歧。
            out.append(_priced(known, cases, li.reference, li.sku))
        elif known and len(matches) <= 1:
            out.append(_priced(known, cases, li.reference, li.sku))
        elif len(matches) == 1:
            out.append(_priced(matches[0], cases, li.reference, li.sku))
        else:
            ambiguous = len(matches) > 1
            out.append(ResolvedLine(
                reference=li.reference, sku=li.sku, cases=cases, product_name=li.reference,
                unresolved=not ambiguous, ambiguous=ambiguous,
                candidates=_candidates(matches) if ambiguous else [],
            ))
    return out


def _apply_llm_resolution(lines: list[ResolvedLine], catalog: Catalog, resolve: Resolver) -> list[ResolvedLine]:
    """只接受目录中存在的候选 SKU，遇到多个候选项就追问。"""
    refs = list({l.reference for l in lines if l.unresolved and l.reference})
    if not refs:
        return lines
    try:
        mapping = resolve(refs)
    except Exception as exc:
        if hands_off_to_worker(classify(exc)):
            raise
        return lines
    out: list[ResolvedLine] = []
    for l in lines:
        if not l.unresolved:
            out.append(l)
            continue
        seen: set[str] = set()
        matched: list[Product] = []
        for sku in mapping.get(l.reference, []) or []:
            p = catalog.by_sku.get(str(sku).lower())
            if p and p.id not in seen:
                seen.add(p.id)
                matched.append(p)
        if len(matched) == 1:
            out.append(_priced(matched[0], l.cases, l.reference, matched[0].sku))
        elif len(matched) > 1:
            l.unresolved, l.ambiguous, l.candidates = False, True, _candidates(matched)
            out.append(l)
        else:
            out.append(l)
    return out


# 分阶段收集缺项

def _collect_gaps(lines: list[ResolvedLine], subtotal: float, terms: EffectiveTerms) -> list[Gap]:
    gaps: list[Gap] = []
    if not lines:
        gaps.append(Gap("no_items", "想订什么？告诉我产品和各要多少箱。"))
    for l in lines:
        if l.cases <= 0:
            gaps.append(Gap("missing_quantity", f"{l.product_name} 要订多少箱？", l.reference))
            continue
        if l.cases > MAX_CASES_PER_LINE:
            gaps.append(Gap("implausible_quantity", f"{l.product_name}：{l.cases:,} 箱看起来像是填错了——请确认你要的数量。", l.reference))
            continue
        if l.ambiguous:
            names = "、".join(c["name"] for c in l.candidates)
            gaps.append(Gap("ambiguous_product", f"「{l.reference}」对上了好几款——你指的是哪一款：{names}？", l.reference, l.candidates))
        elif l.unresolved:
            gaps.append(Gap("unresolved_reference", f"目录里找不到「{l.reference}」——你指的是哪一款？", l.reference))
        elif l.below_moq:
            gaps.append(Gap("below_moq", f"{l.product_name} 至少要 {l.moq_cases} 箱（起订量）——你现在是 {l.cases} 箱。", l.reference))
        elif l.missing_price:
            gaps.append(Gap("missing_price", f"{l.product_name} 没有价格——请确认箱价，或换一款。", l.reference))
    if not gaps and subtotal <= 0:
        gaps.append(Gap("zero_total", "订单总额是 0——请加上有价格的数量或产品。"))
    # 每轮只追问当前阶段的缺项。用户一次提供的其他条款照常保留在草稿里。
    if gaps:
        return gaps
    gaps.extend(Gap("term_conflict", message) for message in terms.conflicts)
    for key, label in TERM_NAMES.items():
        if not getattr(terms, key):
            gaps.append(Gap(f"missing_{key}", f"本单采用什么{label}？"))
    if not terms.ship_to_country:
        gaps.append(Gap("missing_ship_to_country", "本单运往哪个国家？"))
    if not terms.requested_date and not terms.eta_date:
        gaps.append(Gap("missing_requested_date", "您希望什么时候收到货物？"))
    if terms.discount is None:
        gaps.append(Gap("discount_unaddressed", "这张单按目录价，还是有约定的折扣要写上？"))
    return gaps


def discount_pct(slots: PoSlots, subtotal: float) -> float:
    d = slots.discount
    if not d or d.kind == "none" or subtotal <= 0:
        return 0.0
    if d.kind == "percent":
        return max(0.0, float(d.value or 0))
    return max(0.0, float(d.value or 0) / subtotal * 100)


# 统一校验入口

def run_code_check(
    *,
    slots: PoSlots,
    catalog: Catalog,
    rules: list[CommercialRule],
    partnership_id: str,
    ship_to_country: str | None,
    resolve: Resolver | None = None,
    today: str | None = None,
    user_text: str = "",
    terms: EffectiveTerms | None = None,
    contract_prices: dict[str, tuple[float, str]] | None = None,
) -> CheckResult:
    lines = _resolve_lines(slots, catalog, user_text)
    if resolve:
        lines = _apply_llm_resolution(lines, catalog, resolve)
    for line in lines:
        if line.resolved and line.sku and contract_prices and line.sku in contract_prices:
            line.case_price, line.price_evidence = contract_prices[line.sku]
            line.line_total = round(line.case_price * line.cases, 2)
            line.missing_price = False
    terms = terms or resolve_terms(slots, AgentSettings(), ship_to_country=ship_to_country)
    subtotal = round(sum(l.line_total or 0 for l in lines), 2)
    gaps = _collect_gaps(lines, subtotal, terms)

    lines_clean = bool(lines) and subtotal > 0 and all(
        not (l.unresolved or l.ambiguous or l.below_moq or l.missing_price) for l in lines
    )
    rule_results: list[RuleResult] = []
    if lines_clean and rules:
        items = [
            EvalItem(
                product_id=l.product_id or "", sku=l.sku or "", product_name=l.product_name, quantity=l.cases,
                case_pack=l.case_pack, case_price=l.case_price, line_total=l.line_total,
                product=catalog.by_id.get(l.product_id or ""),
            )
            for l in lines if l.resolved
        ]
        ctx = POContext(discount_percentage=discount_pct(slots, subtotal), ship_to_country=terms.ship_to_country, partnership_id=partnership_id)
        rule_results = evaluate_rules(ctx, items, rules, today=today)
    triggered = [r for r in rule_results if r.triggered]
    blocking = [r for r in triggered if r.severity == "block"]
    advisory = [r for r in triggered if r.severity != "block"]
    return CheckResult(
        lines=lines, subtotal=subtotal, gaps=gaps, blocking=blocking, advisory=advisory,
        rule_results=rule_results, terms=terms, ready=not gaps and not blocking,
    )
