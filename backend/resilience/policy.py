"""错误性质对应的补偿策略；本表不负责识别异常。

registry 识别原始异常，classify 查询性质，worker 与路由执行本表的决策。
unknown 默认失败，不重试、不换模型、不计熔断。所有执行失败共用三次总尝试，
业务与基础设施计数分别保存；发布计数独立。基础设施指数退避上限 60 秒，
供应商 Retry-After 是硬下限，只增加等待；超过任务期限直接收尾。业务间隔 5、15 秒。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Mode = Literal["infrastructure", "business", "none"]

# 路由的 `fallback_on` 仍写这些组名。某个 kind 只有在该路由列出它的组时才换模型。
# `invalid_json` 只列在 `data.react` 和未登记的 purpose 上。
GROUP_PROVIDER = "provider"
GROUP_CAPACITY = "capacity"
GROUP_INVALID_JSON = "invalid_json"


@dataclass(frozen=True)
class KindPolicy:
    mode: Mode
    fallback_group: str | None
    breaker: bool
    # 秒。只用于基础设施等待。这种 kind 不等待时为 None。
    base_seconds: float | None = None
    honor_retry_after: bool = False
    side_effect_uncertain: bool = False


def _vendor_outage() -> KindPolicy:
    return KindPolicy(
        "infrastructure", GROUP_PROVIDER, True, base_seconds=1, honor_retry_after=True,
        side_effect_uncertain=True,
    )


# `authentication`、`bad_response`、`quota` 都会换下一个候选：它们的组是 `provider`，
# 每条会降级的路由都列出了这个组。`bad_request` 不换。
# DeepSeek 402 是账户余额。百炼没有 402：欠费是 HTTP 400，免费额度耗尽是 HTTP 429。
POLICIES: dict[str, KindPolicy] = {
    "rate_limited": _vendor_outage(),
    "server_error": _vendor_outage(),
    "timeout": _vendor_outage(),
    "network": _vendor_outage(),
    # 域名不存在再试也不会变。不要跟可重试的断连放在一起。
    "dns": KindPolicy("none", None, False),
    "capacity": KindPolicy("infrastructure", GROUP_CAPACITY, False, base_seconds=5),
    "circuit_open": KindPolicy("none", GROUP_PROVIDER, False),
    "authentication": KindPolicy("none", GROUP_PROVIDER, False),
    "quota": KindPolicy("none", GROUP_PROVIDER, False),
    "bad_response": KindPolicy("none", GROUP_PROVIDER, False, side_effect_uncertain=True),
    "invalid_json": KindPolicy("business", GROUP_INVALID_JSON, False),
    "bad_request": KindPolicy("none", None, False),
    "content_filter": KindPolicy("none", None, False),
    "config": KindPolicy("none", None, False),
    "tool_error": KindPolicy("none", None, False, side_effect_uncertain=True),
    "budget": KindPolicy("none", None, False),
    "permanent": KindPolicy("none", None, False),
    "quality_gate": KindPolicy("none", "quality_gate_failed", False),
    "database": KindPolicy("infrastructure", None, False, base_seconds=5),
    "worker_lost": KindPolicy("infrastructure", None, False, base_seconds=5),
    "unknown": KindPolicy("none", None, False, side_effect_uncertain=True),
}


def kind_policy(name: str) -> KindPolicy:
    """已声明 kind 的策略。其余一律是 `unknown`。"""
    return POLICIES.get(name, POLICIES["unknown"])


def fallback_group(name: str) -> str | None:
    """这个 kind 对应的 `fallback_on` 条目。从不换模型时返回 None。"""
    return kind_policy(name).fallback_group
