"""采购单一轮要填的固定槽位模板。不是订单那一行。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LineItemSlot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # 保留用户说法，SKU 由代码解析，数量单位为箱。
    reference: str
    cases: int
    sku: str | None = None


class Discount(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["none", "amount", "percent"]
    value: float | None = None
    # 保留合同折扣的条款依据。
    source: Literal["customer", "contract"] | None = None
    note: str | None = None

    def describe(self, currency: str = "") -> str:
        if self.kind == "none":
            return "按合同为目录价" if self.source == "contract" else "无折扣"
        head = f"{self.value:g}%" if self.kind == "percent" else f"{currency} {self.value:g}".strip()
        return f"合同折扣 {head}" if self.source == "contract" else f"折扣 {head}"


class PoSlots(BaseModel):
    model_config = ConfigDict(extra="ignore")

    line_items: list[LineItemSlot] = Field(default_factory=list)
    payment_terms: str | None = None
    incoterms: str | None = None
    shipping_method: str | None = None
    # 沿用旧会话中的字段名。用户给出的是期望日期，预计日期由系统另算。
    eta_date: str | None = None
    ship_to_country: str | None = None
    proposals: dict[str, str] = Field(default_factory=dict)
    evidence: dict[str, str] = Field(default_factory=dict)
    discount: Discount | None = None
    notes: str | None = None


class EffectiveTerms(BaseModel):
    """本次核对采用的条款和依据，供草稿、确认校验和下单共用。"""

    payment_terms: str | None = None
    incoterms: str | None = None
    shipping_method: str | None = None
    requested_date: str | None = None
    eta_date: str | None = None
    ship_to_country: str | None = None
    discount: Discount | None = None
    notes: str | None = None
    sources: dict[str, str] = Field(default_factory=dict)
    evidence: dict[str, str] = Field(default_factory=dict)
    conflicts: list[str] = Field(default_factory=list)
