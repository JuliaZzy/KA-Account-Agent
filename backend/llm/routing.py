"""按用途选择主模型和备用模型。策略不含密钥和提示词，llm.calls 把选择写进任务轨迹。

短文本和报表评分优先走千问，结构化抽取、工具、视觉、长报告正文和改写优先走 DeepSeek。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..resilience import KIND_CAPACITY, KIND_INVALID_JSON, KIND_PROVIDER
from ..run_policy import run_budget_for  # noqa: F401

log = logging.getLogger(__name__)

ROUTING_POLICY_VERSION = "model-routing-v1"


class RouteDecision(StrEnum):
    PRIMARY = "primary"
    FALLBACK = "fallback"


class RouteReason(StrEnum):
    POLICY_PRIMARY = "policy_primary"
    PREVIOUS_CANDIDATE_FAILED = "previous_candidate_failed"
    PROVIDER_ERROR = KIND_PROVIDER
    MODEL_CAPACITY = KIND_CAPACITY
    INVALID_JSON = "invalid_json"
    QUALITY_GATE_FAILED = "quality_gate_failed"


@dataclass(frozen=True)
class RouteCandidate:
    provider: str
    model: str


QWEN_FLASH = RouteCandidate("qwen", "qwen3.7-flash")
DEEPSEEK_FLASH = RouteCandidate("deepseek", "deepseek-flash")


@dataclass(frozen=True)
class RoutePolicy:
    task: str
    primary: RouteCandidate
    fallbacks: tuple[RouteCandidate, ...] = ()
    max_tokens: int | None = None
    max_model_calls: int | None = None
    quality_gate: str = "response_parsed"
    fallback_on: tuple[str, ...] = ()

    @property
    def candidates(self) -> tuple[RouteCandidate, ...]:
        return (self.primary, *self.fallbacks)


def _cheap_text(task: str, *, max_tokens: int = 1600, max_model_calls: int | None = 4) -> RoutePolicy:
    return RoutePolicy(
        task=task,
        primary=QWEN_FLASH,
        fallbacks=(DEEPSEEK_FLASH,),
        max_tokens=max_tokens,
        max_model_calls=max_model_calls,
        quality_gate="response_parsed",
        # JSON 格式问题由调用方纠错，厂商和容量问题才换模型。
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    )


def _structured(
    task: str, *, max_tokens: int = 1200, max_model_calls: int = 4, quality_gate: str = "response_parsed",
) -> RoutePolicy:
    return RoutePolicy(
        task=task,
        primary=DEEPSEEK_FLASH,
        fallbacks=(QWEN_FLASH,),
        max_tokens=max_tokens,
        max_model_calls=max_model_calls,
        quality_gate=quality_gate,
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    )


ROUTES: dict[str, RoutePolicy] = {
    "orchestrator.plan": RoutePolicy(
        task="orchestrator.plan",
        primary=QWEN_FLASH,
        fallbacks=(DEEPSEEK_FLASH,),
        max_tokens=1200,
        # 首次生成、一次修复、一次简化、最后一次修复。
        max_model_calls=4,
        quality_gate="response_parsed",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    ),
    "orchestrator.answer": RoutePolicy(
        task="orchestrator.answer",
        primary=QWEN_FLASH,
        fallbacks=(DEEPSEEK_FLASH,),
        max_tokens=1600,
        max_model_calls=2,
        quality_gate="non_empty_answer",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    ),
    "session.title": _cheap_text("session.title", max_tokens=800),
    "translate": _cheap_text("translate"),
    "po.resolve": _cheap_text("po.resolve"),
    "brand.query": _cheap_text("brand.query"),
    "brand.answer": RoutePolicy(
        task="brand.answer",
        primary=QWEN_FLASH,
        fallbacks=(DEEPSEEK_FLASH,),
        max_tokens=1600,
        max_model_calls=2,
        quality_gate="non_empty_answer",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    ),
    # 同一次回复可能连续折多批。每批最多三次，跨批共享聊天调用次数和本用途的输出额度。
    "memory.fold": _cheap_text("memory.fold", max_tokens=4500, max_model_calls=None),
    "contract.select": _cheap_text("contract.select"),
    "contract.reflect": _cheap_text("contract.reflect"),
    "run.answer": RoutePolicy(
        task="run.answer",
        primary=QWEN_FLASH,
        fallbacks=(DEEPSEEK_FLASH,),
        max_tokens=1600,
        max_model_calls=2,
        quality_gate="non_empty_answer",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    ),
    "po.extract": _structured("po.extract"),
    # 同一任务三次分类，每次允许一次生成和两次修复。
    "po.claim": _cheap_text("po.claim", max_model_calls=9),
    # 一节一次抽取，最多三遍（read.MAX_READ_PASSES）。默认 4 次 / 1200 token
    # 会在第 5 节拒绝：家乐氏经销协议选出 10 节，前 4 节已用掉约 1179 个输出 token。
    # 24 次、12000 token 盖住首遍十几节再加两遍补读，仍低于 contract run 的 96 / 192000。
    "contract.extract": _structured("contract.extract", max_tokens=12_000, max_model_calls=24),
    # 报表漏写细分用途时的兜底。正文、评分、改写和可选步骤分别计算额度。
    "report": _structured("report", max_tokens=24_000, max_model_calls=26),
    "report.write": _structured("report.write", max_tokens=16_000, max_model_calls=14),
    # 只打分。改写走 report.revise，不和这次的 10 次额度混在一起。
    "report.review": RoutePolicy(
        task="report.review",
        primary=QWEN_FLASH,
        fallbacks=(DEEPSEEK_FLASH,),
        max_tokens=12_000,
        max_model_calls=10,
        quality_gate="response_parsed",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY),
    ),
    # 硬检查一次，再加上最多两轮改写。输出是整节正文，额度跟撰写对齐。
    "report.revise": _structured("report.revise", max_tokens=16_000, max_model_calls=6),
    "report.optional": _structured("report.optional", max_tokens=12_000, max_model_calls=14),
    "code.fix": _structured("code.fix", max_model_calls=9),
    "data.react": RoutePolicy(
        task="data.react", primary=DEEPSEEK_FLASH, fallbacks=(QWEN_FLASH,),
        max_tokens=8_000, max_model_calls=8,
        quality_gate="response_parsed",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY, KIND_INVALID_JSON),
    ),
    "session.tools": _structured("session.tools"),
    "run.decide": _structured("run.decide"),
}


def policy_for(
    purpose: str | None,
    *,
    requested_model: str = "",
    requested_provider: str = "",
) -> RoutePolicy | None:
    """为每个有名称的用途返回策略，未配置时保留调用方指定的模型。"""
    task = str(purpose or "")
    if not task:
        return None
    policy = ROUTES.get(task)
    if policy is not None:
        return policy
    # 未知用途仍可回退到另一家厂商。
    fallback_by_provider = {
        "deepseek": QWEN_FLASH,
        "qwen": DEEPSEEK_FLASH,
    }
    fallback = fallback_by_provider.get(requested_provider)
    return RoutePolicy(
        task=task,
        primary=RouteCandidate(requested_provider or "unknown", requested_model),
        fallbacks=(fallback,) if fallback is not None else (),
        quality_gate="response_parsed",
        fallback_on=(KIND_PROVIDER, KIND_CAPACITY, KIND_INVALID_JSON),
    )


def quality_check(policy: RoutePolicy, body: Any) -> tuple[bool, str]:
    """接受响应前按路由检查基本格式。"""
    if policy.quality_gate == "response_parsed":
        # 非法 JSON 已由 _interpret 拒绝。
        return True, "response_parsed"
    if policy.quality_gate == "non_empty_answer":
        return (bool(str(body or "").strip()), "non_empty_answer")
    if policy.quality_gate == "valid_task_plan":
        if not isinstance(body, dict) or not isinstance(body.get("tasks"), list):
            return False, "tasks_not_array"
        items = body["tasks"]
        ids = [str(item.get("id") or "") for item in items if isinstance(item, dict)]
        if (
            len(ids) != len(items)
            or any(not item_id for item_id in ids)
            or len(set(ids)) != len(ids)
        ):
            return False, "invalid_task_id"
        known = set(ids)
        for item in items:
            # 新计划从名称推导类型，旧计划可能自带类型。
            if not isinstance(item, dict) or item.get("kind") not in {None, "", "agent", "tool"}:
                return False, "invalid_task_kind"
            if not str(item.get("name") or "").strip():
                return False, "empty_task_name"
            dependencies = item.get("depends_on") or []
            if not isinstance(dependencies, list):
                return False, "unknown_dependency"
            dependency_ids = [str(dep) for dep in dependencies]
            if any(dep not in known for dep in dependency_ids):
                return False, "unknown_dependency"
        # 依赖环交给规划器报告 plan_cycle。在这里回退可能用一份空计划掩盖错误。
        return True, "valid_task_plan"
    if policy.quality_gate == "valid_po_slots":
        if not isinstance(body, dict) or not isinstance(body.get("line_items"), list):
            return False, "line_items_not_array"
        if not isinstance(body.get("reply_language"), str) or not body["reply_language"].strip():
            return False, "missing_reply_language"
        return True, "valid_po_slots"
    reason = f"unknown_quality_gate:{policy.quality_gate}"
    log.warning("quality gate rejected: task=%s gate=%s", policy.task, policy.quality_gate)
    return False, reason


def route_payload(
    policy: RoutePolicy,
    candidate: RouteCandidate,
    *,
    index: int,
    decision: RouteDecision,
    reason: RouteReason,
    reason_detail: str | None = None,
    fallback_from: str | None = None,
) -> dict[str, Any]:
    """为一次路由决策构造不含敏感信息的轨迹。"""
    return {
        "route_task": policy.task,
        "policy_version": ROUTING_POLICY_VERSION,
        "selected_provider": candidate.provider,
        "selected_model": candidate.model,
        "candidate_index": index,
        "decision": decision.value,
        "reason": reason.value,
        "reason_detail": reason_detail,
        "fallback_from": fallback_from,
        "max_tokens": policy.max_tokens,
        "max_model_calls": policy.max_model_calls,
        "quality_gate": policy.quality_gate,
    }
