"""通过 Frankfurter（欧洲央行）查汇率。不需要 API key。

https://api.frankfurter.dev/v1/latest?amount=1&from=CNY&to=EUR
只读的背景——不是我们已经存着的账本总额的来源。
旧域名 api.frankfurter.app 会 301 到这里。Cloudflare 拒绝 urllib 的默认
User-Agent（错误 1010），所以请求必须自己带一个。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode

from ..resilience import ClassifiedError, ProviderError, observe_error, tool_error_result

FRANKFURTER_URL = "https://api.frankfurter.dev/v1/latest"
# Cloudflare 的 1010 会拒绝 urllib 默认的 User-Agent。带上任意明确的值即可。
_USER_AGENT = "KA_Account/1.0"
_PROVIDER = "frankfurter"

# 模型可能生成常见别名；Frankfurter 需要 ISO 货币代码。
_ALIASES = {
    "RMB": "CNY",
    "CNH": "CNY",
    "DOLLAR": "USD",
    "EURO": "EUR",
    "YEN": "JPY",
    "POUND": "GBP",
}

SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "exchange_rate",
        "description": (
            "查询汇率（欧洲央行，经由 Frankfurter）。"
            "用于货币换算的问题；不要编造汇率。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "base_currency": {
                    "type": "string",
                    "description": "源货币的 ISO 代码，例如 CNY、USD、EUR（也接受 RMB）",
                },
                "target_currency": {
                    "type": "string",
                    "description": "目标货币的 ISO 代码，例如 EUR、USD、CNY",
                },
                "amount": {
                    "type": "number",
                    "description": "要换算的源货币金额（默认 1）",
                },
            },
            "required": ["base_currency", "target_currency"],
        },
    },
}


def _code(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    return _ALIASES.get(text, text)


def quote(base: str, target: str, *, amount: float = 1.0) -> dict[str, Any]:
    base_c, target_c = _code(base), _code(target)
    if not base_c or not target_c:
        raise ValueError("base_currency and target_currency required")
    if base_c == target_c:
        return {
            "base": base_c, "target": target_c, "amount": amount,
            "rate": 1.0, "converted": amount, "date": None, "source": "identity",
        }
    from ..redis_store import fx_get, fx_put

    cached = fx_get(base_c, target_c)
    if cached and cached.get("rate") is not None:
        rate = float(cached["rate"])
        return {
            "base": base_c, "target": target_c, "amount": amount,
            "rate": rate, "converted": amount * rate,
            "date": cached.get("date"), "source": cached.get("source") or "cache",
        }
    url = f"{FRANKFURTER_URL}?{urlencode({'amount': amount, 'from': base_c, 'to': target_c})}"
    req = urllib.request.Request(
        url, method="GET", headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode())
    except Exception as err:
        observe_error(err, boundary="exchange_rate", provider=_PROVIDER, model="quote", operation="exchange.quote")
        raise
    if not isinstance(payload, dict):
        raise ProviderError(_PROVIDER, "quote", "bad_response")
    rates = payload.get("rates") or {}
    rate = rates.get(target_c)
    if rate is None:
        raise ClassifiedError(
            "bad_request",
            f"no rate for {base_c}->{target_c}; check currency codes",
            code="PROVIDER_BAD_REQUEST",
        )
    amt = float(payload.get("amount") or amount)
    converted = float(rate)
    # 带了 amount= 时，Frankfurter 把换算后的金额放在 rates[target]。
    unit = converted / amt if amt else converted
    source = "European Central Bank (Frankfurter)"
    fx_put(base_c, target_c, rate=unit, date=payload.get("date"), source=source)
    return {
        "base": base_c,
        "target": target_c,
        "amount": amt,
        "rate": unit,
        "converted": converted,
        "date": payload.get("date"),
        "source": source,
    }


def run(arguments: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
    base = arguments.get("base_currency")
    target = arguments.get("target_currency")
    if not str(base or "").strip() or not str(target or "").strip():
        return {"ok": False, "data": None, "error": "base_currency and target_currency required"}
    try:
        amount = float(arguments.get("amount") if arguments.get("amount") is not None else 1)
    except (TypeError, ValueError):
        return {"ok": False, "data": None, "error": "amount must be a number"}
    if amount <= 0:
        return {"ok": False, "data": None, "error": "amount must be positive"}
    try:
        return {"ok": True, "data": quote(str(base), str(target), amount=amount), "error": None}
    except Exception as err:
        return tool_error_result(err)
