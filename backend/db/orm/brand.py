"""品牌及其工作台配置。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampCol


class Brand(Base):
    __tablename__ = "brands"
    __table_args__ = (Index("ix_brands_name_trgm", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    # 问句里的中文名和常见写法。匹配时先对别名做精确比较，再走名称的模糊匹配。
    aliases: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, default=list, server_default=text("'{}'::text[]"),
    )
    preferred_currency: Mapped[str] = mapped_column(String(3), default="USD")
    created_at: Mapped[datetime] = mapped_column(TimestampCol)
    updated_at: Mapped[datetime] = mapped_column(TimestampCol)


class BrandAgentSettings(Base):
    __tablename__ = "brand_agent_settings"

    brand_id: Mapped[str] = mapped_column(ForeignKey("brands.id"), primary_key=True)
    # 旧版保存配置时会顺带写入系统默认值，须与新版主动填写的同值区分。
    explicit_terms: Mapped[bool | None] = mapped_column(Boolean)
    payment_terms: Mapped[str | None] = mapped_column(String(16))
    incoterms: Mapped[str | None] = mapped_column(String(8))
    shipping_method: Mapped[str | None] = mapped_column(String(16))
    eta_days: Mapped[int | None] = mapped_column(Integer)
    operating_context: Mapped[str | None] = mapped_column(Text)
    min_po_confidence: Mapped[float | None] = mapped_column(Float)
    tone: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TimestampCol)
