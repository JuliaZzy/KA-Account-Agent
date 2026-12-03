"""embedding 禁止隐藏重试，发送前预留预算，失败和并发都不能超发。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest

from backend.brand_knowledge.rag import embed
from backend.db import utcnow
from backend.llm.calls import ModelBudgetExceeded
from backend.llm.context import bind_call_context


def setup(db, monkeypatch, *, max_calls=1, failure=None):
    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://embedding.invalid/v1")
    monkeypatch.setenv("EMBEDDING_API_KEY", "test-key")
    calls, options, closed = [], [], []

    class SDK:
        def __init__(self, **kwargs):
            options.append(kwargs)
            self.embeddings = self

        def create(self, **kwargs):
            calls.append(kwargs)
            if failure is not None:
                raise failure
            return SimpleNamespace(data=[SimpleNamespace(embedding=[1.0, 2.0]) for _ in kwargs["input"]],
                                   usage=SimpleNamespace(prompt_tokens=2))

        def close(self):
            closed.append(True)

    monkeypatch.setattr("openai.OpenAI", SDK)
    run, _ = db.create_agent_run("dist-1", "u-a", "brand", "embedding-budget", {}, max_model_calls=max_calls)
    db.claim_chat_turn(run["id"], "worker", utcnow() + timedelta(minutes=5))
    step = db.insert_step(run["id"], "tool", "品牌检索", {})
    return run, step, calls, options, closed


def test_multiple_batches_stop_before_second_network_request(db, monkeypatch):
    run, step, calls, options, closed = setup(db, monkeypatch)
    with bind_call_context(db=db, run_id=run["id"], step_id=step["id"]), pytest.raises(ModelBudgetExceeded):
        embed(["段落"] * 11)
    assert options[0]["max_retries"] == 0
    assert len(calls) == 1 and closed
    assert db.model_budget(run["id"])["model_calls"] == 1
    assert db.find_agent_run_by_id(run["id"])["embedding_attempts"] == 1


def test_native_failure_is_recorded_and_not_retried_inside_sdk(db, monkeypatch):
    error = httpx.ConnectError("断连")
    run, step, calls, _, closed = setup(db, monkeypatch, failure=error)
    with bind_call_context(db=db, run_id=run["id"], step_id=step["id"]), pytest.raises(httpx.ConnectError) as caught:
        embed(["问题"])
    assert caught.value is error and len(calls) == 1 and closed
    assert db.model_budget(run["id"])["model_calls"] == 1
    call = db.run_trace("dist-1", run["id"])["model_calls"][0]
    assert call["error_json"]["kind"] == "network"
    assert call["error_json"]["exception"] == "httpx.ConnectError"


def test_concurrent_embedding_reservations_share_remaining_budget(db, monkeypatch):
    run, _, _, _, _ = setup(db, monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: db.reserve_embedding_attempt(run["id"]), range(2)))
    assert sorted(results) == [False, True]
    assert db.model_budget(run["id"])["model_calls"] == 1
