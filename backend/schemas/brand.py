"""经销商没有另外说明时，工作台填上的品牌级条款。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

PaymentTerms = Literal["50_50", "100_prepaid", "net_30", "net_60"]
Incoterms = Literal["FOB", "CIF", "EXW", "DDP", "DAP", "CFR"]
ShippingMethod = Literal["sea", "air", "express", "land"]

PAYMENT_TERMS_VALUES: tuple[str, ...] = ("50_50", "100_prepaid", "net_30", "net_60")
# 明确预付款和尾款的支付节点，避免模型自行解释。
PAYMENT_TERMS_LABELS: dict[str, str] = {
    "50_50": "下单时预付 50%，货到验收后再付 50% 尾款",
    "100_prepaid": "下单时 100% 预付",
    "net_30": "收货后 30 天付款",
    "net_60": "收货后 60 天付款",
}
INCOTERMS_VALUES: tuple[str, ...] = ("FOB", "CIF", "EXW", "DDP", "DAP", "CFR")
SHIPPING_METHOD_VALUES: tuple[str, ...] = ("sea", "air", "express", "land")


ORDER_TERMS = {
    "payment_terms": PAYMENT_TERMS_VALUES,
    "incoterms": INCOTERMS_VALUES,
    "shipping_method": SHIPPING_METHOD_VALUES,
}


class AgentSettings(BaseModel):
    """未明确维护的品牌条款保留空值。"""

    model_config = ConfigDict(extra="ignore")

    payment_terms: PaymentTerms | None = None
    incoterms: Incoterms | None = None
    shipping_method: ShippingMethod | None = None
    eta_days: int | None = None
    operating_context: str | None = None
    min_po_confidence: float = 0.0
    tone: str = "语气温暖、直接、专业。句子短。不说空话。"

    @field_validator("operating_context")
    @classmethod
    def _cap_context(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        return v[:2000] if v else None
