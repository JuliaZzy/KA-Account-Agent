"""把模型输出收成一个 JSON 对象。

整段被 ```json 围栏包住时先剥掉。对象后面多出来的说明、重复的 JSON，
以及字符串里的原始换行，都不再整段作废。真正没写完的 JSON 仍然报错，交给原有重试。
被放宽收进来的那一次记在 `json_extra_data_tolerated`，不悄悄吞掉。
"""

from __future__ import annotations

import contextvars
import json
import re
from typing import Any

_OUTER_FENCE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.IGNORECASE | re.DOTALL)
_DECODER = json.JSONDecoder(strict=False)
_tolerated: contextvars.ContextVar[bool] = contextvars.ContextVar("json_extra_data_tolerated", default=False)


def take_json_tolerance() -> bool:
    """这次解析有没有放过多余内容或字符串里的控制字符。读一次就清掉。"""
    flag = _tolerated.get()
    _tolerated.set(False)
    return flag


def parse_json_loose(text: str) -> Any:
    """兼容旧调用：不查必填字段，收进第一个完整对象。"""
    return parse_model_json(text)


def parse_model_json(text: str, required: set[str] | None = None) -> dict[str, Any]:
    """从左到右取第一个字段齐全的对象。后面的废话和重复对象忽略。"""
    raw = (text or "").strip()
    fenced = _OUTER_FENCE.match(raw)
    body = fenced.group(1).strip() if fenced else raw
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and _ready(parsed, required):
        _tolerated.set(False)
        return parsed
    chosen = _first_ready(body, required)
    if chosen is None:
        raise json.JSONDecodeError("no schema-valid object", body, 0)
    _tolerated.set(True)
    return chosen


def _ready(obj: dict[str, Any], required: set[str] | None) -> bool:
    return required is None or required.issubset(obj)


def _first_ready(body: str, required: set[str] | None) -> dict[str, Any] | None:
    idx = 0
    while True:
        start = body.find("{", idx)
        if start < 0:
            return None
        try:
            obj, end = _DECODER.raw_decode(body, start)
        except json.JSONDecodeError:
            idx = start + 1
            continue
        if isinstance(obj, dict) and _ready(obj, required):
            return obj
        idx = end
