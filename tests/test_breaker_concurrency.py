"""用真实 Redis 验证探测抢占、过期换票和迟到请求的代次隔离。"""

import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from backend.redis_store import client
from backend.resilience import breaker


@pytest.fixture
def circuit(monkeypatch):
    brand = f"concurrency-{uuid.uuid4().hex}"
    monkeypatch.setenv("KA_ACCOUNT_CIRCUIT_FAILURES", "1")
    monkeypatch.setenv("KA_ACCOUNT_CIRCUIT_COOLDOWN_SECONDS", "30")
    yield brand
    client().delete(*breaker._keys(brand))


def half_open(brand):
    breaker.record_failure(breaker.acquire(brand))
    assert not breaker.acquire(brand).allowed
    # 删除冷却键等价于冷却到期，避免依赖实际等待与调度时序。
    client().delete(f"circuit:{brand}:open")


def test_concurrent_half_open_only_grants_one_unique_probe(circuit):
    half_open(circuit)
    barrier = Barrier(12)

    def acquire(_):
        barrier.wait(timeout=10)
        return breaker.acquire(circuit)

    with ThreadPoolExecutor(max_workers=12) as pool:
        tickets = list(pool.map(acquire, range(12)))
    winners = [ticket for ticket in tickets if ticket.allowed]
    assert len(winners) == 1
    assert winners[0].probing and winners[0].token
    assert client().get(f"circuit:{circuit}:probe") == winners[0].token


@pytest.mark.parametrize("completion", [breaker.release, breaker.record_success, breaker.record_failure])
def test_expired_probe_cannot_change_replacement_ticket(circuit, completion):
    half_open(circuit)
    old = breaker.acquire(circuit)
    client().delete(f"circuit:{circuit}:probe")
    new = breaker.acquire(circuit)
    assert old.probing and new.probing and old.token != new.token
    before = client().mget(breaker._keys(circuit))
    completion(old)
    assert client().mget(breaker._keys(circuit)) == before
    assert not breaker.acquire(circuit).allowed
    breaker.record_success(new)
    assert breaker.acquire(circuit).allowed
    assert client().get(f"circuit:{circuit}:failures") is None


@pytest.mark.parametrize("completion", [breaker.record_success, breaker.record_failure])
def test_late_normal_request_cannot_change_new_open_epoch(circuit, completion):
    old = breaker.acquire(circuit)
    opener = breaker.acquire(circuit)
    breaker.record_failure(opener)
    assert old.epoch != client().get(f"circuit:{circuit}:epoch")
    before = client().mget(breaker._keys(circuit))
    completion(old)
    assert client().mget(breaker._keys(circuit)) == before
    half_epoch = client().get(f"circuit:{circuit}:epoch")
    client().delete(f"circuit:{circuit}:open")
    probe = breaker.acquire(circuit)
    breaker.record_success(probe)
    assert half_epoch != client().get(f"circuit:{circuit}:epoch")
    completion(old)
    assert client().get(f"circuit:{circuit}:failures") is None


def test_redis_fail_open_has_no_right_to_modify_recovered_state(circuit, monkeypatch):
    real_client = breaker.client

    def unavailable():
        raise RedisConnectionError("不可用")

    monkeypatch.setattr(breaker, "client", unavailable)
    ticket = breaker.acquire(circuit)
    assert ticket.allowed and ticket.token is None and ticket.epoch is None
    monkeypatch.setattr(breaker, "client", real_client)
    half_open(circuit)
    before = client().mget(breaker._keys(circuit))
    breaker.record_success(ticket)
    breaker.record_failure(ticket)
    assert client().mget(breaker._keys(circuit)) == before
