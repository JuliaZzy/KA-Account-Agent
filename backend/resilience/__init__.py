"""异常识别、补偿策略和 Redis 熔断的公共入口。

registry 识别原始异常，errors 保留诊断，policy 决定动作，breaker 维护并发状态。
worker 和模型路由只执行决策，不另建分类表。
"""

from . import breaker
from .errors import (
    KIND_CAPACITY,
    KIND_INVALID_JSON,
    KIND_PROVIDER,
    UNKNOWN_CODE,
    ClassifiedError,
    ErrorKind,
    ModelCapacityExceeded,
    ProviderError,
    budget_text,
    classify,
    hands_off_to_worker,
    observe_error,
    parse_retry_after,
    redact,
    safe_text,
    to_error_json,
    tool_error_result,
)
from .policy import fallback_group, kind_policy

__all__ = [
    "KIND_CAPACITY",
    "KIND_INVALID_JSON",
    "KIND_PROVIDER",
    "UNKNOWN_CODE",
    "ClassifiedError",
    "ErrorKind",
    "ModelCapacityExceeded",
    "ProviderError",
    "breaker",
    "budget_text",
    "classify",
    "fallback_group",
    "hands_off_to_worker",
    "kind_policy",
    "observe_error",
    "parse_retry_after",
    "redact",
    "safe_text",
    "to_error_json",
    "tool_error_result",
]
