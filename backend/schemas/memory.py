"""常驻备忘和备忘页请求体。写入者身份只来自请求头。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Memory(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int | None = None
    partnership_id: str
    user_id: str | None = None
    kind: Literal["preference", "fact", "instruction", "event"] = "fact"
    content: str
    source: Literal["user", "chat", "system"] = "user"
    session_id: str | None = None
    is_active: bool = True
    last_recalled_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class MemoryIn(BaseModel):
    content: str
    kind: str = "fact"


class MemoryActive(BaseModel):
    active: bool
