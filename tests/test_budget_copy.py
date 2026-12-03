"""额度文案按 scope 取，三处读同一张表。"""

from types import SimpleNamespace

from backend.llm.calls import ModelBudgetExceeded
from backend.orchestrator.speak import failed_turn_text
from backend.resilience import budget_text, classify
from backend.services.run_worker import _settle

TURN = "这次的内容比较多，已经到了单次的上限，可以缩小范围后再问一次。"


def test_budget_text_only_org_mentions_tomorrow():
    assert "明天" in budget_text("org")
    assert budget_text("run") == TURN
    assert budget_text("route") == TURN
    assert "明天" not in budget_text("run")
    assert "明天" not in budget_text("route")


def test_failed_turn_uses_the_same_sentences():
    assert "明天" in failed_turn_text({"code": "QUOTA_EXCEEDED", "scope": "org"})
    assert failed_turn_text({"code": "QUOTA_EXCEEDED", "scope": "run"}) == TURN
    assert failed_turn_text({"code": "QUOTA_EXCEEDED", "scope": "route"}) == TURN


def test_settle_writes_the_scope_sentence(monkeypatch):
    seen: dict[str, object] = {}

    def _finalize(_db, _run_id, outcome, lease_owner=""):
        seen["error"] = outcome.error
        return True

    monkeypatch.setattr("backend.services.run_worker.finalize_run", _finalize)
    for scope in ("org", "run", "route"):
        exc = ModelBudgetExceeded(scope)
        _settle(SimpleNamespace(record_recovery_action=lambda *args: None), "run-1", exc, kind=classify(exc), retry_after=(), worker_id="w")
        error = seen["error"]
        assert error["message"] == budget_text(scope)
        assert error["scope"] == scope
        assert error["code"] == "QUOTA_EXCEEDED"
