"""原始异常识别表：只决定错误性质，不包含重试、降级或熔断动作。

新增 unknown 的处理时，在 RULES 登记完整类型名和适用边界，再在 policy 配置该 kind。
必须限定边界；同名异常或普通本地 TimeoutError 不能被误当作供应商故障。
"""

from __future__ import annotations

import http.client
import json
import smtplib
import socket
import ssl
import urllib.error
from dataclasses import dataclass
from typing import Any

import httpx
from openai import APIConnectionError, APITimeoutError

EXTERNAL = frozenset({"provider", "mcp", "ocr", "web_search", "exchange_rate", "smtp", "retrieval", "broker"})
RPC_KINDS = {-32000: "network", -32001: "timeout", -32600: "bad_request", -32601: "bad_request",
             -32602: "bad_request", -32603: "server_error", -32700: "bad_response"}


@dataclass(frozen=True)
class ErrorRule:
    exception: str
    kind: str
    boundaries: frozenset[str]
    code: str | None = None
    operation: str | None = None


# 业务自己确认的异常在这里登记；完整模块名避免仅靠短类名发生碰撞。
RULES: tuple[ErrorRule, ...] = ()


def _unresolved_name(exc: BaseException) -> bool:
    """Name or service not known 是确定性失败。临时解析失败仍走 network。"""
    current: BaseException | None = exc
    for _ in range(6):
        if current is None:
            return False
        if isinstance(current, socket.gaierror):
            text = str(current)
            if current.errno == socket.EAI_NONAME or "Name or service not known" in text or "nodename nor servname" in text:
                return True
        nxt = current.__cause__
        if not isinstance(nxt, BaseException) or nxt is current:
            reason = getattr(current, "reason", None)
            nxt = reason if isinstance(reason, BaseException) and reason is not current else None
        current = nxt
    return False


def identify(exc: BaseException, context: dict[str, Any]) -> tuple[str, str | None] | None:
    boundary = context.get("boundary")
    names = {f"{cls.__module__}.{cls.__qualname__}" for cls in type(exc).__mro__}
    for rule in RULES:
        if (boundary in rule.boundaries and rule.exception in names
                and (rule.operation is None or rule.operation == context.get("operation"))):
            return rule.kind, rule.code
    if boundary == "tool" and context.get("operation") == "tool.timeout" and isinstance(exc, TimeoutError):
        return "timeout", "TOOL_TIMEOUT"
    if boundary == "database":
        if any(name in names for name in ("sqlalchemy.exc.OperationalError", "psycopg.OperationalError")):
            return "database", "DATABASE_UNAVAILABLE"
    if boundary not in EXTERNAL:
        return None
    if boundary == "broker" and names & {"kombu.exceptions.OperationalError", "redis.exceptions.ConnectionError"}:
        return "network", "BROKER_NETWORK"
    if boundary == "smtp":
        if isinstance(exc, smtplib.SMTPAuthenticationError):
            return "authentication", "SMTP_AUTHENTICATION"
        if isinstance(exc, smtplib.SMTPServerDisconnected):
            return "network", "SMTP_DISCONNECTED"
        if isinstance(exc, smtplib.SMTPResponseException):
            return ("server_error" if 400 <= exc.smtp_code < 500 else "bad_request"), "SMTP_REJECTED"
    rpc = getattr(getattr(exc, "error", None), "code", None)
    if boundary == "mcp" and isinstance(rpc, int):
        kind = RPC_KINDS.get(rpc, "tool_error")
        return kind, f"MCP_{kind.upper()}"
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    # urllib.HTTPError 的 HTTP 状态位于 code，RPC 的 code 已在上面区分。
    if status is None and isinstance(exc, urllib.error.HTTPError):
        status = exc.code
    if isinstance(status, int) and status > 0:
        if status == 429:
            return "rate_limited", None
        if status == 408:
            return "timeout", None
        if status == 402:
            return "quota", None
        if status >= 500:
            return "server_error", None
        if status in (401, 403):
            return "authentication", None
        return ("bad_request" if status >= 400 else "bad_response"), None
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (TimeoutError, httpx.TimeoutException, APITimeoutError)):
        return "timeout", None
    if _unresolved_name(exc) or (isinstance(reason, BaseException) and _unresolved_name(reason)):
        return "dns", "DNS_UNRESOLVED"
    if isinstance(reason, (ConnectionError, httpx.TransportError, APIConnectionError,
                           ssl.SSLError, socket.gaierror, http.client.HTTPException)):
        return "network", None
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "bad_response", None
    return None
