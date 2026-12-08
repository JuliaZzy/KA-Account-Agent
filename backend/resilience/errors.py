"""原始异常的观测、统一分类与脱敏记录；补偿动作由 policy 决定。

已有原异常只添加来源上下文。ClassifiedError 保留给本系统主动产生的领域错误。
"""

from __future__ import annotations

import json
import math
import re
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from .policy import POLICIES, kind_policy
from .registry import identify

_PROVIDER_CODES = {
    "rate_limited": "PROVIDER_RATE_LIMITED",
    "server_error": "PROVIDER_SERVER_ERROR",
    "timeout": "PROVIDER_TIMEOUT",
    "network": "PROVIDER_NETWORK",
    "dns": "DNS_UNRESOLVED",
    "bad_request": "PROVIDER_BAD_REQUEST",
    "authentication": "PROVIDER_AUTHENTICATION",
    "quota": "PROVIDER_QUOTA",
    "content_filter": "PROVIDER_CONTENT_FILTER",
    "bad_response": "PROVIDER_BAD_RESPONSE",
    "circuit_open": "PROVIDER_CIRCUIT_OPEN",
}

_REDACTIONS = (
    re.compile(r"Bearer \S+"),
    re.compile(r"sk-[\w-]{8,}"),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"(?i)([?&](?:api[_-]?key|key|token|access_token|secret)=)[^&\s#]+"),
    re.compile(r"api[_-]?key=\S+", re.IGNORECASE),
    re.compile(r"(?i)authorization\s*:\s*\S+"),
)


class ClassifiedError(Exception):
    """边界在抛出时声明了 kind。`classify` 只读这个声明。"""

    kind: str = "unknown"
    code: str | None = None
    # Run 上的码与模型行上的码不同时才设。`classify` 优先用它。
    run_code: str | None = None
    boundary: str = "declared"

    def __init__(
        self,
        kind: str | None = None,
        message: str = "",
        *,
        code: str | None = None,
        run_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = self.kind if kind is None else kind
        if code is not None:
            self.code = code
        if run_code is not None:
            self.run_code = run_code


class ModelCapacityExceeded(ClassifiedError):
    """本地并发槽满了，这次没有座位。"""

    kind = "capacity"
    code = "MODEL_CAPACITY_EXCEEDED"
    boundary = "capacity"

    def __init__(self, brand: str, model: str, message: str | None = None) -> None:
        self.brand = brand
        self.model = model
        super().__init__(message=message or f"model capacity is full for {brand}")


@dataclass
class ProviderError(ClassifiedError):
    """本系统主动产生的厂商领域错误；不用于转换已有 HTTP/SDK 异常。"""

    boundary = "provider"
    provider: str
    model: str
    kind: str
    status_code: int | None = None
    retry_after_seconds: float | None = None
    request_id: str | None = None
    # 原始 SDK/HTTP 异常，日志和 model_calls.error_json 能看到比一句摘要更多的内容。
    cause_type: str | None = None
    cause: str | None = None
    # 响应体前 500 字，已经过 redact。没有响应体就是 None。
    body: str | None = None

    def __post_init__(self) -> None:
        Exception.__init__(self, self._message())

    @property
    def retryable(self) -> bool:
        """能不能等，只看策略表。构造时不能另传一个相反的旗标。"""
        return kind_policy(self.kind).mode != "none"

    @property
    def code(self) -> str:
        return _PROVIDER_CODES.get(self.kind, "PROVIDER_ERROR")

    def _message(self) -> str:
        status = f" HTTP {self.status_code}" if self.status_code else ""
        return f"{self.kind}{status} from {self.provider} {self.model}".strip()


def parse_retry_after(value: str | None) -> float | None:
    """供应商要求等待的秒数；缺失或无效的头返回 None。"""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def redact(text: str) -> str:
    """去掉响应体里的密钥、URL 用户信息、查询参数和 Authorization 头。"""
    for pattern in _REDACTIONS:
        text = pattern.sub("[redacted]", text)
    return text


def safe_text(value: Any, limit: int = 500) -> str:
    """先脱敏再截断。先截断会把密钥切成匹配不上规则的半截。"""
    text = value if isinstance(value, str) else str(value)
    if limit < 0:
        limit = 0
    return redact(text)[:limit]


def _header(headers: Any, name: str) -> str | None:
    if not headers:
        return None
    try:
        value = headers.get(name)
        if value is None:
            value = headers.get(name.lower())
        if value is None:
            value = next((v for k, v in headers.items() if str(k).lower() == name.lower()), None)
    except Exception:
        return None
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _response_body(response: Any) -> str | None:
    if response is None:
        return None
    try:
        text = response.text
    except Exception:
        return None
    if not isinstance(text, str) or not text:
        return None
    return safe_text(text)


def _body_of(exc: BaseException) -> str | None:
    """读 `exc.response.text`。读不到就当没有响应体。"""
    body = _response_body(getattr(exc, "response", None))
    if body is not None:
        return body
    # urllib 的响应体是流；只读取一次并缓存脱敏摘要，避免多次记录丢失响应体。
    import urllib.error

    if isinstance(exc, urllib.error.HTTPError):
        if hasattr(exc, "_error_body"):
            return exc._error_body
        try:
            raw = exc.read()
            body = safe_text(raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw)
        except Exception:
            body = None
        exc._error_body = body
    return body


def _status_of(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status > 0:
        return status
    response = getattr(exc, "response", None)
    if response is None:
        return None
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and status > 0:
        return status
    return None


# 路由 fallback_on 使用组名，不逐个列出细分错误。
KIND_CAPACITY = "capacity"
KIND_PROVIDER = "provider"
KIND_INVALID_JSON = "invalid_json"
UNKNOWN_CODE = "UNKNOWN"

BUDGET_TURN = "这次的内容比较多，已经到了单次的上限，可以缩小范围后再问一次。"
BUDGET_TEXT = {
    "org": "今天的额度已经用完，请明天再试。",
    "run": BUDGET_TURN,
    "route": BUDGET_TURN,
}


def budget_text(scope: str | None) -> str:
    """用户能看到的额度句子。只有 `org` 是日额度。"""
    if scope in BUDGET_TEXT:
        return BUDGET_TEXT[scope]
    return BUDGET_TURN


@dataclass(frozen=True)
class ErrorKind:
    """声明好的 kind，以及写到 Run 上的码。策略在 `policy`。"""

    name: str
    code: str

    @property
    def retryable(self) -> bool:
        return kind_policy(self.name).mode != "none"


def observe_error(
    exc: BaseException, *, boundary: str, provider: str | None = None,
    model: str | None = None, operation: str | None = None,
) -> BaseException:
    """只给同一个原始异常添加来源上下文，不替换类型、消息、异常链或 traceback。"""
    context = dict(getattr(exc, "_error_context", {}))
    context.update({key: value for key, value in {
        "boundary": boundary, "provider": provider, "model": model, "operation": operation,
    }.items() if value is not None})
    exc._error_context = context
    return exc


def classify(exc: BaseException) -> ErrorKind:
    """声明的领域错误直接读取；原始异常只通过识别表判定，未知仍为 unknown。"""
    if isinstance(exc, ClassifiedError):
        if exc.kind not in POLICIES:
            return ErrorKind("unknown", UNKNOWN_CODE)
        return ErrorKind(exc.kind, str(exc.run_code or exc.code or _code_for(exc.kind)))
    found = identify(exc, getattr(exc, "_error_context", {}))
    if found is None or found[0] not in POLICIES:
        return ErrorKind("unknown", UNKNOWN_CODE)
    name, code = found
    return ErrorKind(name, code or _PROVIDER_CODES.get(name) or _code_for(name))


def _code_for(kind: str) -> str:
    if kind == "invalid_json":
        return "INVALID_JSON"
    if kind == "capacity":
        return "MODEL_CAPACITY_EXCEEDED"
    if kind == "budget":
        return "QUOTA_EXCEEDED"
    if kind == "permanent":
        return "PERMANENT"
    if kind == "unknown":
        return UNKNOWN_CODE
    return kind.upper()


def to_error_json(
    exc: BaseException, *, provider: str | None = None, model: str | None = None,
) -> dict[str, Any]:
    """`model_calls` 和 `agent_runs` 共用这一份。`code` 只来自 `classify`。"""
    stored = getattr(exc, "error_json", None)
    if isinstance(stored, dict):
        return dict(stored)
    kind = classify(exc)
    context = getattr(exc, "_error_context", {})
    declared_provider = provider or context.get("provider") or _text_attr(exc, "provider") or _text_attr(exc, "brand")
    declared_model = model or context.get("model") or _text_attr(exc, "model")
    status = _status_of(exc)
    if status is None and context:
        value = getattr(exc, "code", None)
        status = value if isinstance(value, int) and value >= 100 else None
    body = getattr(exc, "body", None)
    if not isinstance(body, str):
        body = _body_of(exc)
    body = safe_text(body) if body is not None else None
    cause = exc.__cause__ or exc.__context__ or getattr(exc, "reason", None)
    payload: dict[str, Any] = {
        "code": kind.code,
        "kind": kind.name,
        "boundary": _boundary(exc),
        "provider": declared_provider,
        "model": declared_model,
        "status": status if isinstance(status, int) else None,
        "provider_code": _provider_code(body if isinstance(body, str) else None),
        "upstream_code": getattr(exc, "code", None) if isinstance(getattr(exc, "code", None), (str, int)) else None,
        "retryable": kind.retryable,
        "message": safe_text(exc),
        "body": body if isinstance(body, str) else None,
        "request_id": _request_id_of(exc) or _header(_headers_of(exc), "x-request-id"),
        "retry_after_seconds": _retry_after_of(exc),
        "operation": context.get("operation"),
        "smtp_code": getattr(exc, "smtp_code", None),
        "smtp_response": safe_text(exc.smtp_error) if hasattr(exc, "smtp_error") else None,
        "cause_type": _text_attr(exc, "cause_type") or (type(cause).__name__ if cause is not None else None),
        "cause": _safe_attr(exc, "cause") or (safe_text(cause) if cause is not None else None),
    }
    payload["exc_type"] = type(exc).__name__
    payload["exc_module"] = type(exc).__module__
    payload["exception"] = f"{type(exc).__module__}.{type(exc).__qualname__}"
    payload["traceback"] = redact("".join(traceback.format_exception(exc)))[-4000:]
    chain, seen = [], set()
    cause = exc.__cause__ or exc.__context__
    while cause is not None and id(cause) not in seen and len(chain) < 8:
        seen.add(id(cause))
        chain.append({"type": f"{type(cause).__module__}.{type(cause).__qualname__}", "message": safe_text(cause)})
        cause = cause.__cause__ or cause.__context__
    payload["cause_chain"] = chain
    return payload


def _provider_code(body: str | None) -> str | None:
    """只为记录取响应体里的厂商码。不参与分类。"""
    if not isinstance(body, str) or not body.lstrip().startswith("{"):
        return None
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        nested = error.get("code")
        if isinstance(nested, (str, int)) and str(nested).strip():
            return str(nested).strip()[:80]
    top = payload.get("code")
    if isinstance(top, (str, int)) and str(top).strip():
        return str(top).strip()[:80]
    if isinstance(error, dict):
        kind = error.get("type")
        if isinstance(kind, str) and kind.strip():
            return kind.strip()[:80]
    return None


def _safe_attr(exc: BaseException, name: str) -> str | None:
    text = _text_attr(exc, name)
    if text is None:
        return None
    return safe_text(text)


def _text_attr(exc: BaseException, name: str) -> str | None:
    value = getattr(exc, name, None)
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _boundary(exc: BaseException) -> str:
    """kind 是在哪一层声明的。没声明就是 `unknown`。"""
    if isinstance(exc, ClassifiedError):
        return exc.boundary
    return str(getattr(exc, "_error_context", {}).get("boundary") or "unknown")


def tool_error_result(err: BaseException, *, code: str | None = None) -> dict[str, Any]:
    """工具失败的统一形状。`code` 缺省用 `classify`；MCP 仍传自己的 ToolErrorCode（D2）。"""
    return {
        "ok": False,
        "data": None,
        "error": safe_text(err),
        "code": code if code is not None else classify(err).code,
        "error_json": to_error_json(err),
    }


def hands_off_to_worker(kind: ErrorKind) -> bool:
    """基础设施失败离开这次执行，重新入队。业务重试不走这里。

    子工具把 `invalid_json` 收成 `{ok: false}` 交给父 run。没有人接住时，Worker 才按业务重试扣次数。
    """
    return kind_policy(kind.name).mode == "infrastructure"


def _headers_of(exc: BaseException) -> Any:
    response = getattr(exc, "response", None)
    if response is not None:
        headers = getattr(response, "headers", None)
        if headers:
            return headers
    return getattr(exc, "headers", None)


def _request_id_of(exc: BaseException) -> str | None:
    value = getattr(exc, "request_id", None)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _retry_after_of(exc: BaseException) -> float | None:
    value = getattr(exc, "retry_after_seconds", None)
    if value is not None:
        return parse_retry_after(str(value))
    return parse_retry_after(_header(_headers_of(exc), "Retry-After"))
