"""Redis 原子熔断状态机：唯一探测票与代次共同隔离迟到请求。

Redis 故障时放行但不发可写票，恢复后该调用也无权修改熔断状态。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from redis.exceptions import RedisError

from ..config import env
from ..redis_store import client


def _keys(brand: str) -> list[str]:
    return [f"circuit:{brand}:{suffix}" for suffix in ("failures", "open", "probe", "epoch")]


_ACQUIRE = """
local epoch = redis.call('GET', KEYS[4])
if not epoch then
  epoch = ARGV[4]
  redis.call('SET', KEYS[4], epoch)
end
local ttl = redis.call('TTL', KEYS[2])
if ttl > 0 then return {0, 0, ttl, epoch} end
local failures = tonumber(redis.call('GET', KEYS[1]) or '0')
if failures < tonumber(ARGV[1]) then return {1, 0, 0, epoch} end
if redis.call('SET', KEYS[3], ARGV[3], 'NX', 'EX', ARGV[2]) then
  return {1, 1, 0, epoch}
end
return {0, 0, tonumber(ARGV[2]), epoch}
"""

_COMPLETE = """
if redis.call('GET', KEYS[4]) ~= ARGV[1] then return 0 end
if ARGV[3] == '1' then
  if redis.call('GET', KEYS[3]) ~= ARGV[2] then return 0 end
elseif redis.call('EXISTS', KEYS[2]) == 1 or redis.call('EXISTS', KEYS[3]) == 1 then
  return 0
end
if ARGV[4] == 'release' then
  if ARGV[3] == '1' then redis.call('DEL', KEYS[3]) end
  return 1
end
if ARGV[4] == 'success' then
  redis.call('DEL', KEYS[1], KEYS[2], KEYS[3])
  if ARGV[3] == '1' then redis.call('SET', KEYS[4], ARGV[7]) end
  return 1
end
local count = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], math.max(tonumber(ARGV[6]) * 10, 300))
if ARGV[3] == '1' then redis.call('DEL', KEYS[3]) end
if count >= tonumber(ARGV[5]) then
  redis.call('SET', KEYS[2], '1', 'EX', ARGV[6])
  redis.call('SET', KEYS[4], ARGV[7])
end
return 1
"""


@dataclass(frozen=True)
class CircuitTicket:
    brand: str
    allowed: bool
    retry_after_seconds: float | None = None
    probing: bool = False
    token: str | None = None
    epoch: str | None = None


def failure_threshold() -> int:
    return _int("KA_ACCOUNT_CIRCUIT_FAILURES", 5)


def cooldown_seconds() -> int:
    return max(1, _int("KA_ACCOUNT_CIRCUIT_COOLDOWN_SECONDS", 30))


def acquire(brand: str) -> CircuitTicket:
    name = brand or "unknown"
    threshold = failure_threshold()
    if threshold <= 0:
        return CircuitTicket(brand=name, allowed=True)
    token = uuid.uuid4().hex
    try:
        allowed, probing, retry, epoch = client().eval(
            _ACQUIRE, 4, *_keys(name), threshold, max(cooldown_seconds(), 60), token, uuid.uuid4().hex,
        )
        if isinstance(epoch, bytes):
            epoch = epoch.decode()
        return CircuitTicket(name, bool(allowed), float(retry) or None, bool(probing), token, str(epoch))
    except RedisError:
        return CircuitTicket(brand=name, allowed=True)


def _complete(ticket: CircuitTicket | None, action: str) -> None:
    if ticket is None or not ticket.allowed or not ticket.token or not ticket.epoch:
        return
    if action == "failure" and failure_threshold() <= 0:
        return
    try:
        client().eval(
            _COMPLETE, 4, *_keys(ticket.brand), ticket.epoch, ticket.token, int(ticket.probing),
            action, failure_threshold(), cooldown_seconds(), uuid.uuid4().hex,
        )
    except RedisError:
        return


def record_success(ticket: CircuitTicket | None) -> None:
    """迟到普通请求和过期探测票都不能清除后来打开的熔断。"""
    _complete(ticket, "success")


def record_failure(ticket: CircuitTicket | None) -> None:
    """只有当前代次的合法票才能计入失败或重新打开熔断。"""
    _complete(ticket, "failure")


def release(ticket: CircuitTicket | None) -> None:
    if ticket is not None and ticket.probing:
        _complete(ticket, "release")


def _int(name: str, default: int) -> int:
    try:
        return int(env(name) or default)
    except ValueError:
        return default
