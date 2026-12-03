"""纯恢复决策：错误识别与执行动作解耦，调用层只负责执行明确的决策。"""

from dataclasses import asdict, dataclass
from typing import Any, Literal

from .policy import kind_policy

POLICY_VERSION = "recovery-v1"
Action = Literal["requeue", "fallback", "repair", "degrade", "fail", "manual_review"]


@dataclass(frozen=True)
class RecoveryContext:
    layer: Literal["scheduler", "route", "repair", "optional", "tool"] = "scheduler"
    side_effect: bool = False
    required: bool = True
    remaining: int = 1
    fallback_on: tuple[str, ...] = ()
    uncertain: bool = False


@dataclass(frozen=True)
class RecoveryDecision:
    action: Action
    reason: str
    mode: str = "none"
    policy_version: str = POLICY_VERSION

    def record(self, *, remaining: int, wait_seconds: float = 0) -> dict[str, Any]:
        return {**asdict(self), "remaining": remaining, "wait_seconds": wait_seconds}


def decide(error: dict[str, Any], context: RecoveryContext) -> RecoveryDecision:
    kind = str(error.get("kind") or "unknown")
    policy = kind_policy(kind)
    if context.side_effect and (context.uncertain or error.get("manual_review") or policy.side_effect_uncertain):
        return RecoveryDecision("manual_review", "side_effect_result_uncertain")
    if kind == "budget":
        return RecoveryDecision("fail", "budget_exhausted")
    if context.layer == "optional" and not context.required:
        return RecoveryDecision("degrade", "optional_step_failed")
    if context.remaining <= 0:
        return RecoveryDecision("fail", "attempts_exhausted")
    if context.layer == "route" and policy.fallback_group in context.fallback_on:
        return RecoveryDecision("fallback", f"{kind}_candidate_failed")
    if context.layer == "repair" and kind in {"invalid_json", "sql_invalid", "quality_gate"}:
        return RecoveryDecision("repair", f"{kind}_content_invalid")
    if context.layer == "scheduler" and not context.side_effect and policy.mode != "none":
        return RecoveryDecision("requeue", f"{kind}_retry", policy.mode)
    return RecoveryDecision("fail", f"{kind}_not_recoverable_here")


def content_repair(reason: str, *, remaining: int, kind: str = "invalid_json") -> RecoveryDecision:
    """修复器保留自己的循环与预算，行动原因统一记录，不能触发传输重试。"""
    from ..llm.context import current_call_context

    error = {"kind": kind, "message": reason, "boundary": "content"}
    decision = decide(error, RecoveryContext(layer="repair", remaining=remaining))
    context = current_call_context()
    if context.db is not None and context.run_id:
        context.db.record_recovery_action(context.run_id, error, decision.record(remaining=remaining),
                                          content_repair=decision.action == "repair")
    return decision


def optional_failure(exc: BaseException) -> RecoveryDecision:
    """可选步骤的降级同样由策略决定，预算耗尽不能伪装成成功降级。"""
    from ..llm.context import current_call_context
    from .errors import to_error_json

    error = to_error_json(exc)
    decision = decide(error, RecoveryContext(layer="optional", required=False))
    context = current_call_context()
    if context.db is not None and context.run_id:
        context.db.record_recovery_action(context.run_id, error, decision.record(remaining=0))
    return decision
