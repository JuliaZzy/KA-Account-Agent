"""时间线文案。只在写入事件时调用，不读库。

`purpose` 仍交给路由表。这里用 `activity_key`（schema 名，没有就等于 purpose）
决定模型步骤画什么。找不到标签、或明确标成不画的，返回 None，页面不出现这一行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ..resilience import classify

# 带 activity 的公开帧只留这些键。activity_key 不在里面。
PUBLIC_ACTIVITY_KEYS = frozenset({
    "display",
    "activity",
    "error_kind",
    "tool_name",
    "task_id",
    "projected_from",
    "child_run_id",
})

_OBJECT_LIMIT = 24


@dataclass(frozen=True)
class _ModelLabel:
    running: str
    done: str
    noun: str
    kind: str


@dataclass(frozen=True)
class _ToolLabel:
    running: str
    done: str
    noun: str
    kind: str
    fields: tuple[str, ...] = ()
    pair: bool = False


MODEL_LABELS: dict[str, _ModelLabel] = {
    "orchestrator.plan": _ModelLabel("正在拆解任务", "已拆解任务", "拆解任务", "plan"),
    "orchestrator.answer": _ModelLabel("正在整理回复", "已整理回复", "整理回复", "write"),
    "data.react": _ModelLabel("正在分析数据", "已分析数据", "数据分析", "think"),
    "report_plan": _ModelLabel("正在规划月报结构", "已规划月报结构", "规划月报结构", "plan"),
    "report_charts": _ModelLabel("正在设计图表", "已设计图表", "设计图表", "write"),
    "code_wizards": _ModelLabel("正在提炼洞察", "已提炼洞察", "提炼洞察", "think"),
    "code_wizard": _ModelLabel("正在提炼洞察", "已提炼洞察", "提炼洞察", "think"),
    "report.write": _ModelLabel("正在撰写月报", "已撰写月报", "撰写月报", "write"),
    "report.review": _ModelLabel("正在审阅月报", "已审阅月报", "审阅月报", "check"),
    "report.revise": _ModelLabel("正在修改月报", "已修改月报", "修改月报", "write"),
    "code.fix": _ModelLabel("正在修复代码", "已修复代码", "修复代码", "fix"),
    "po.extract": _ModelLabel("正在提取采购单信息", "已提取采购单信息", "提取采购单信息", "query"),
}

# 路由表里有、页面不画的 purpose。新增 purpose 必须进 MODEL_LABELS 或这里。
HIDDEN_PURPOSES = frozenset({
    "memory.fold",
    "session.title",
    "report",
    "report.optional",
    "po.claim",
    "po.resolve",
    "contract.extract",
    "contract.select",
    "contract.reflect",
    "brand.query",
    "brand.answer",
    "translate",
    "run.answer",
    "session.tools",
    "run.decide",
})

TOOL_LABELS: dict[str, _ToolLabel] = {
    "report.draft": _ToolLabel(
        "正在生成报告", "已生成报告", "生成报告", "tool",
        ("period", "month", "named_period"),
    ),
    "data.query": _ToolLabel("正在查询 {target}", "已查询 {target}", "数据查询", "query", ("question", "message")),
    "web_search": _ToolLabel("正在联网检索 {target}", "已联网检索", "联网检索", "search", ("query",)),
    "brand.search": _ToolLabel(
        "正在查询品牌资料 {target}", "已查询品牌资料", "查询品牌资料", "query", ("question", "message"),
    ),
    "contract.read": _ToolLabel("正在读合同 {target}", "已读合同", "读合同", "tool", ("name", "filename")),
    "po.draft": _ToolLabel("正在起草采购单", "已起草采购单", "起草采购单", "tool"),
    "translate": _ToolLabel("正在翻译", "已翻译", "翻译", "tool"),
    "exchange_rate": _ToolLabel("正在查询汇率 {target}", "已查询汇率", "查询汇率", "query", pair=True),
    "send_email": _ToolLabel("正在发送邮件", "已发送邮件", "发送邮件", "tool"),
}

# 会话工具注册表上的静态短句，不含对象。事件文案仍由 build_activity 生成。
TOOL_STARTED_DISPLAY: dict[str, str] = {
    name: spec.running.replace(" {target}", "").replace("{target}", "")
    for name, spec in TOOL_LABELS.items()
}

# 断连和域名解析不要写成「模型服务繁忙」，那个句子只留给厂商 429 和超时。
_BUSY = frozenset({"rate_limited", "server_error", "timeout"})
_FAILURE_REASONS = {
    "rate_limited": "服务繁忙",
    "server_error": "服务繁忙",
    "timeout": "服务繁忙",
    "network": "网络不可用",
    "dns": "域名无法解析",
    "capacity": "排队等待资源",
    "invalid_json": "输出格式有误",
    "quality_gate": "质量检查未通过",
    "budget": "已达本次运行上限",
    "authentication": "服务暂不可用",
    "quota": "服务暂不可用",
    "config": "服务暂不可用",
}

_MODEL_EVENTS = frozenset({"model.started", "model.completed", "model.failed"})
_TOOL_EVENTS = frozenset({"tool.started", "tool.completed", "tool.failed"})


def tool_error_kind(error: Any) -> str:
    """工具失败的 kind。异常走 classify；已有 error_json.kind 的直接用；否则 tool_error。"""
    if isinstance(error, BaseException):
        return classify(error).name
    if isinstance(error, dict):
        kind = error.get("kind")
        if isinstance(kind, str) and kind.strip():
            return kind.strip()
    return "tool_error"


def copy_targets(tool_name: str, source: dict[str, Any] | None) -> dict[str, str]:
    """从工具参数里抄白名单字段。邮件正文、SQL、prompt 不在这里。"""
    spec = TOOL_LABELS.get(str(tool_name or ""))
    if spec is None or not isinstance(source, dict):
        return {}
    keys = ("base_currency", "target_currency") if spec.pair else spec.fields
    copied: dict[str, str] = {}
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            copied[key] = value.strip()
    return copied


def build_activity(
    event_type: str,
    payload: dict[str, Any],
    *,
    now: datetime,
    run_id: str,
    parent_span_id: str | None,
) -> dict[str, Any] | None:
    """生成 activity。None 表示这一行不进时间线。投影副本已有 activity 时不要再调。"""
    if event_type in _MODEL_EVENTS:
        return _model_activity(event_type, payload, now=now, run_id=run_id, parent_span_id=parent_span_id)
    if event_type in _TOOL_EVENTS:
        return _tool_activity(event_type, payload, now=now, run_id=run_id, parent_span_id=parent_span_id)
    if event_type == "run.retry_scheduled":
        return _retry_activity(payload, now=now, run_id=run_id, parent_span_id=parent_span_id)
    if event_type == "run.requeued_by_sweeper":
        return _span(
            span_id=f"retry:{run_id}:sweeper",
            parent_span_id=parent_span_id,
            run_id=run_id,
            kind="retry",
            status="done",
            label="任务中断，已自动继续",
            noun="自动继续",
            now=now,
        )
    return None


def _model_activity(
    event_type: str,
    payload: dict[str, Any],
    *,
    now: datetime,
    run_id: str,
    parent_span_id: str | None,
) -> dict[str, Any] | None:
    call_id = _text(payload.get("call_id"))
    if not call_id:
        return None
    label = _model_label(payload)
    if label is None:
        return None
    if event_type == "model.failed" and payload.get("will_retry"):
        # 解析失败但还会再问。活动条上不记成步骤失败，避免写进最终回复。
        return None
    if event_type == "model.failed":
        status, text = "failed", _failure(label.noun, _text(payload.get("error_kind")))
    elif event_type == "model.completed":
        status, text = "done", label.done
    else:
        status, text = "running", label.running
    return _span(
        span_id=f"model:{call_id}",
        parent_span_id=parent_span_id,
        run_id=run_id,
        kind=label.kind,
        status=status,
        label=text,
        noun=label.noun,
        now=now,
    )


def _section_phrase(raw: Any) -> str:
    if not isinstance(raw, list):
        return ""
    titles: list[str] = []
    for item in raw:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = _text(item.get("section")) or ""
        else:
            text = ""
        if text and text not in titles:
            titles.append(text)
    return "、".join(titles)


def _revise_label(payload: dict[str, Any]) -> _ModelLabel | None:
    """改写按章节命名。没有章节名时用「正在修改月报」，不要落到审阅。"""
    activity_key = _text(payload.get("activity_key"))
    purpose = _text(payload.get("purpose"))
    if activity_key != "report_revise" and purpose != "report.revise":
        return None
    phrase = _section_phrase(payload.get("sections"))
    if not phrase:
        return MODEL_LABELS["report.revise"]
    return _ModelLabel(
        f"正在修改{phrase}章节",
        f"已修改{phrase}章节",
        f"修改{phrase}章节",
        "write",
    )


def _model_label(payload: dict[str, Any]) -> _ModelLabel | None:
    """先查 schema 名。report_section 这类名字不在表里，再落到 purpose。"""
    revise = _revise_label(payload)
    if revise is not None:
        return revise
    activity_key = _text(payload.get("activity_key"))
    purpose = _text(payload.get("purpose"))
    if activity_key:
        if activity_key in MODEL_LABELS:
            return MODEL_LABELS[activity_key]
        if activity_key in HIDDEN_PURPOSES:
            return None
    if purpose in MODEL_LABELS:
        return MODEL_LABELS[purpose]
    return None


def _tool_activity(
    event_type: str,
    payload: dict[str, Any],
    *,
    now: datetime,
    run_id: str,
    parent_span_id: str | None,
) -> dict[str, Any] | None:
    name = _text(payload.get("tool_name"))
    spec = TOOL_LABELS.get(name or "")
    if spec is None:
        return None
    task_id = _text(payload.get("task_id"))
    tool_call_id = _text(payload.get("tool_call_id"))
    if task_id:
        span_id = f"tool:{task_id}"
    elif tool_call_id:
        span_id = f"tool:{tool_call_id}"
    else:
        return None
    # 事件写在自己这趟 run 上、span 又等于这趟 run 的任务时，会指向自己。
    if parent_span_id and parent_span_id == span_id:
        parent_span_id = None
    target = _tool_target(spec, payload)
    title = _clip(_text(payload.get("title")) or "")
    # 规划器有时把用户的「下单」写进标题。采购单这一步只是起草，标题不能写成已经下达。
    if title and name == "po.draft" and _PO_COMMIT.search(title):
        title = None
    if event_type == "tool.failed":
        status = "failed"
        text = _failure(spec.noun, _text(payload.get("error_kind")))
    elif title:
        status = "done" if event_type == "tool.completed" else "running"
        text = title
    elif event_type == "tool.completed":
        status = "done"
        text = _fill(spec.done, target)
    else:
        status = "running"
        text = _fill(spec.running, target)
    return _span(
        span_id=span_id,
        parent_span_id=parent_span_id,
        run_id=run_id,
        kind=spec.kind,
        status=status,
        label=text,
        noun=spec.noun,
        now=now,
    )


def _retry_activity(
    payload: dict[str, Any],
    *,
    now: datetime,
    run_id: str,
    parent_span_id: str | None,
) -> dict[str, Any]:
    kind = _retry_kind(payload)
    seconds = _wait_seconds(payload, now)
    if kind in _BUSY:
        if seconds is None or seconds <= 1:
            label = "模型服务繁忙，稍后自动重试"
        else:
            label = f"模型服务繁忙，约 {seconds} 秒后自动重试"
    elif kind == "capacity":
        label = "正在排队等待模型资源"
    elif kind == "invalid_json":
        label = "输出格式有误，正在重新生成"
    else:
        label = "服务暂时不可用，自动重试中"
    return _span(
        span_id=f"retry:{run_id}:{_retry_index(payload)}",
        parent_span_id=parent_span_id,
        run_id=run_id,
        kind="retry",
        status="done",
        label=label,
        noun="自动重试",
        now=now,
    )


def _retry_kind(payload: dict[str, Any]) -> str:
    named = _text(payload.get("error_kind"))
    if named:
        return named
    # 没座位的事件把 capacity 写在顶层。error.kind 是 infrastructure，不能拿它盖掉。
    kind = _text(payload.get("kind"))
    if kind == "capacity":
        return kind
    error = payload.get("error")
    if isinstance(error, dict):
        return _text(error.get("kind")) or ""
    return kind or ""


def _retry_index(payload: dict[str, Any]) -> str:
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    for value in (error.get("infrastructure_attempts"), payload.get("attempts")):
        if isinstance(value, int) and value > 0:
            return str(value)
    return "1"


def _wait_seconds(payload: dict[str, Any], now: datetime) -> int | None:
    raw = payload.get("available_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        when = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0, int((when - now).total_seconds() + 0.999))


def _tool_target(spec: _ToolLabel, payload: dict[str, Any]) -> str | None:
    sources = [payload]
    for key in ("input", "args"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            sources.append(nested)
    if spec.pair:
        base = _first(sources, "base_currency")
        quote = _first(sources, "target_currency")
        if base and quote:
            return _clip(f"{base}/{quote}")
        return None
    for field in spec.fields:
        found = _first(sources, field)
        if found:
            return _clip(found)
    return None


def _first(sources: list[dict[str, Any]], key: str) -> str | None:
    for source in sources:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


_PO_COMMIT = re.compile(r"下达|下单|入库|提交")


def _clip(text: str) -> str | None:
    compact = " ".join(text.split())
    if not compact:
        return None
    lowered = compact.lower()
    if "select" in lowered and "from" in lowered:
        return None
    if len(compact) <= _OBJECT_LIMIT:
        return compact
    return compact[:_OBJECT_LIMIT] + "…"


def _fill(template: str, target: str | None) -> str:
    if "{target}" not in template:
        return template
    if not target:
        return template.replace(" {target}", "").replace("{target}", "").strip()
    return template.format(target=target)


def _failure(noun: str, kind: str) -> str:
    reason = _FAILURE_REASONS.get(kind, "调用失败")
    return f"{noun}未成功（{reason}）"


def _span(
    *,
    span_id: str,
    parent_span_id: str | None,
    run_id: str,
    kind: str,
    status: str,
    label: str,
    noun: str,
    now: datetime,
) -> dict[str, Any]:
    return {
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "run_id": run_id,
        "kind": kind,
        "status": status,
        "label": label,
        "noun": noun,
        "ts": int(now.timestamp() * 1000),
    }


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None
