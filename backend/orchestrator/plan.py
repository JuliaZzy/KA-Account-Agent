"""解析编排计划。模型只生成任务，实际执行由 worker 完成。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from ..db import Database
from ..llm import calls as model_calls
from ..llm.calls import ModelOutputError
from ..memory import attach, prompt_turns
from ..services.run_names import StepStatus, StepType, step_name
from ..tools import all_schemas
from .prompt import plan_system

AGENT_NAMES = frozenset({"po", "contract", "report", "brand", "data"})
# What the planner writes. The suffix is how code tells an agent from a tool, so the model never
# has to state a `kind` that could disagree with the name.
AGENT_ALIASES = {f"{name}_agent": name for name in AGENT_NAMES}
AGENT_TOOLS = {
    "po": "po.draft",
    "contract": "contract.read",
    "report": "report.draft",
    "data": "data.query",
    "brand": "brand.search",
}
AGENT_RUN_TYPES = {
    "po": "po",
    "contract": "contract",
    "report": "report",
    "data": "data",
    "brand": "brand",
}
RESULT_STATUSES = frozenset({"succeeded", "failed", "skipped"})


class InvalidPlan(ValueError):
    """The PLAN graph still cannot be dispatched after the correction budget.

    The message is what the desk shows. `code` is the stable reason for the trace.
    """

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


# 首次生成后修复一次，再简化一次，最后允许一次修复。
PLAN_FOLLOWUPS = ("repair", "degrade", "repair")
PLAN_ATTEMPTS = len(PLAN_FOLLOWUPS) + 1
PLAN_FAILURE_MESSAGE = "系统出错，请稍后再试。"
PLAN_UNUSABLE_NOTE = "计划没有生成，不要声称已经查过或已经起草。"
UNKNOWN_TOOL_ERROR = "工具或代理不存在"
DANGLING_TASK_ERROR = "依赖的任务没能执行"


@dataclass(frozen=True)
class PlanIssue:
    """One problem in a plan. Fatal problems reject the plan; the rest can be dropped."""

    code: str
    message: str
    fatal: bool = False
    task_id: str | None = None


@dataclass
class PlanDraft:
    """What the parent dispatches after the planner has had its attempts.

    `rejected` are tasks that stayed illegal. They are already failure envelopes.
    `unusable` means the document itself never became a plan: the answer must say so.
    """

    tasks: list[PlanTask]
    rejected: list[dict[str, Any]] = field(default_factory=list)
    unusable: bool = False
    note: str | None = None
    # 模型只抽取，不判断权限。缺字段按空处理，旧回复仍能解析。
    company_mentions: list[str] = field(default_factory=list)
    refers_to_current: bool = False
    # 清单里没有的操作。有可执行任务时丢掉，避免拒绝把草稿也取消。
    declined: dict[str, str] | None = None


@dataclass
class PlanTask:
    id: str
    kind: str
    name: str
    input: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    # 给时间线分组用的短标题。旧计划没有这一项，页面回退到注册表标签。
    title: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def plan_schema() -> dict[str, Any]:
    return {
        "name": "orchestrator_plan", "strict": True,
        "schema": {
            "type": "object", "additionalProperties": False,
            "properties": {
                "tasks": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False,
                    "properties": {
                        "id": {"type": "string"},
                        "name": {"type": "string"},
                        "input": {"type": "object"},
                        "depends_on": {"type": "array", "items": {"type": "string"}},
                        "title": {"type": "string"},
                    },
                    "required": ["id", "name", "input", "depends_on", "title"],
                }},
                "company_mentions": {"type": "array", "items": {"type": "string"}},
                "refers_to_current": {"type": "boolean"},
                "declined": {
                    "anyOf": [
                        {"type": "null"},
                        {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "action": {"type": "string"},
                                "reason": {
                                    "type": "string",
                                    "enum": ["not_supported", "need_user_confirm"],
                                },
                            },
                            "required": ["action", "reason"],
                        },
                    ],
                },
            },
            "required": ["tasks", "company_mentions", "refers_to_current", "declined"],
        },
    }


def company_mentions_from(raw: Any) -> list[str]:
    """计划 JSON 里的公司名。只保留非空字符串，大小写相同的只留第一次。"""
    if not isinstance(raw, dict):
        return []
    values = raw.get("company_mentions")
    if not isinstance(values, list):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            continue
        name = " ".join(item.split())
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        found.append(name)
    return found


def refers_to_current_from(raw: Any) -> bool:
    return isinstance(raw, dict) and raw.get("refers_to_current") is True


_DECLINE_REASONS = frozenset({"not_supported", "need_user_confirm", "need_file"})
# 只看用户原话。计划模型会把「查条款」改写成「解析上传」，那句话不能当成用户要交文件。
_UPLOAD_ASK = re.compile(
    r"上传|请附上|附上文件|附上合同|附上协议|附件|导入合同|导入协议|解析.{0,8}(?:合同|协议|文件|附件)"
)
_FILE_PARSE_ACTION = re.compile(r"上传|解析|附件|合同文件|协议文件")


def declined_from(raw: Any) -> dict[str, str] | None:
    """计划里的拒绝。理由不在枚举里、或动作为空，就当没有拒绝。"""
    if not isinstance(raw, dict):
        return None
    body = raw.get("declined")
    if not isinstance(body, dict):
        return None
    action = body.get("action")
    reason = body.get("reason")
    if not isinstance(action, str) or not isinstance(reason, str):
        return None
    action = " ".join(action.split())
    reason = reason.strip()
    if not action or reason not in _DECLINE_REASONS:
        return None
    if len(action) > 32:
        action = action[:32].rstrip()
    return {"action": action, "reason": reason}


def user_asked_to_upload(message: str) -> bool:
    """用户这句是在交文件。计划任务里的「解析上传」不算。"""
    return bool(_UPLOAD_ASK.search(message or ""))


def route_missing_contract_file(
    tasks: list[PlanTask],
    message: str,
    attachments: list[str],
    planner_declined: dict[str, str] | None,
) -> tuple[list[PlanTask], dict[str, str] | None] | None:
    """没有附件时，合同解析不能直接跑。

    用户说了要上传：拿掉解析任务，留下请他们附上文件的事实，不改去查数。
    用户没说上传：这条解析是计划走错了，改成查已有条款。
    返回 None 表示计划不用改。
    """
    if attachments:
        return None
    upload = user_asked_to_upload(message)
    contract_ids = {task.id for task in tasks if task.kind == "agent" and task.name == "contract"}
    pretended = bool(planner_declined and _FILE_PARSE_ACTION.search(planner_declined.get("action") or ""))
    if not contract_ids and not (upload or (not tasks and pretended)):
        return None
    if upload:
        kept = [
            replace(task, depends_on=[dep for dep in task.depends_on if dep not in contract_ids])
            for task in tasks
            if task.id not in contract_ids
        ]
        return kept, {"action": "上传合同", "reason": "need_file"}
    if contract_ids:
        rewritten: list[PlanTask] = []
        for task in tasks:
            if task.id not in contract_ids:
                rewritten.append(task)
                continue
            rewritten.append(PlanTask(
                id=task.id, kind="agent", name="data",
                input={"question": (message or "")[:500]},
                depends_on=list(task.depends_on),
                title=task.title or "查询合同条款",
            ))
        return rewritten, None
    return [PlanTask(
        id="contract_terms", kind="agent", name="data",
        input={"question": (message or "")[:500]},
        title="查询合同条款",
    )], None


def declined_fact(declined: dict[str, str]) -> str:
    """交给回答模型的系统事实。话由代码写，不由计划模型写。"""
    action = declined["action"]
    if declined["reason"] == "need_file":
        return (
            "【系统事实】用户要上传合同，但这一轮没有附件。未解析、未入库。"
            "请他们附上合同文件。不要改去查已有条款。"
        )
    if declined["reason"] == "need_user_confirm":
        return (
            f"【系统事实】用户请求的操作：{action}。"
            "本助手不能代为确认或提交，需要用户在页面上自己确认后才会执行。未执行任何修改。"
        )
    return f"【系统事实】用户请求的操作：{action}。本助手没有该操作，未执行任何修改。"


def declined_result(declined: dict[str, str]) -> dict[str, Any]:
    """放进这一轮结果。没有 error，回答不能把它说成工具失败。"""
    return {
        "id": "declined",
        "name": "system",
        "ok": True,
        "status": "declined",
        "payload": {
            "system_fact": declined_fact(declined),
            "action": declined["action"],
            "reason": declined["reason"],
            "executed": False,
        },
    }


def tool_name_for(task: PlanTask) -> str:
    if task.kind == "agent":
        return AGENT_TOOLS[task.name]
    return task.name


def run_type_for(task: PlanTask) -> str:
    if task.kind == "agent":
        return AGENT_RUN_TYPES[task.name]
    return "tool"


def _short_title(value: Any) -> str:
    """规划器给这一步起的短标题。工具名（a.b）不当标题，留给注册表。"""
    if not isinstance(value, str):
        return ""
    compact = " ".join(value.split())
    if not compact or re.fullmatch(r"[a-z][a-z0-9_]+(?:\.[a-z][a-z0-9_]+)+", compact):
        return ""
    if len(compact) <= 24:
        return compact
    return compact[:24] + "…"


def parse_tasks(raw: Any) -> list[PlanTask]:
    tasks, _dropped, _unknown_ids = _accept(raw)
    return tasks


def _accept(raw: Any) -> tuple[list[PlanTask], dict[str, int], set[str]]:
    """Keep the runnable tasks and count what the model emitted that we refused.

    `unknown_agent` is a name outside the registry. A later task that still
    depends on that id fails the whole plan; the count is how often the model
    does it, including calls that still succeed because nothing depended on it.
    """
    items = raw.get("tasks") if isinstance(raw, dict) else None
    dropped = {"unknown_agent": 0, "duplicate_id": 0, "incomplete": 0, "extra_po": 0}
    unknown_ids: set[str] = set()
    if not isinstance(items, list):
        return [], dropped, unknown_ids
    out: list[PlanTask] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            dropped["incomplete"] += 1
            continue
        task_id = str(item.get("id") or "").strip()
        name = str(item.get("name") or "").strip()
        # A `kind` from an older plan (checkpoints, replays) is read only to reject a bad value or an
        # unknown agent; whether the task is an agent is decided by its name alone.
        hint = str(item.get("kind") or "").strip()
        if not task_id:
            dropped["incomplete"] += 1
            continue
        if task_id in seen:
            dropped["duplicate_id"] += 1
            continue
        if not name or hint not in ("", "agent", "tool"):
            dropped["incomplete"] += 1
            continue
        agent = AGENT_ALIASES.get(name) or (name if name in AGENT_NAMES else None)
        if agent is not None:
            kind, name = "agent", agent
        elif name.endswith("_agent") or hint == "agent":
            dropped["unknown_agent"] += 1
            unknown_ids.add(task_id)
            continue
        else:
            kind = "tool"
        payload = item.get("input") if isinstance(item.get("input"), dict) else {}
        deps = [str(dep) for dep in (item.get("depends_on") or []) if isinstance(dep, str) and dep]
        seen.add(task_id)
        out.append(PlanTask(
            id=task_id, kind=kind, name=name, input=dict(payload), depends_on=deps,
            title=_short_title(item.get("title")),
        ))
    before = len(out)
    out = _one_po(out)
    dropped["extra_po"] += before - len(out)
    return out, dropped, unknown_ids


def _present_drops(dropped: dict[str, int]) -> dict[str, int] | None:
    kept = {key: value for key, value in dropped.items() if value}
    return kept or None


def _one_po(tasks: list[PlanTask]) -> list[PlanTask]:
    kept: list[PlanTask] = []
    saw_po = False
    for task in tasks:
        if task.kind == "agent" and task.name == "po":
            if saw_po:
                continue
            saw_po = True
        kept.append(task)
    return kept


def scheduled(tasks: list[PlanTask]) -> list[PlanTask]:
    """Drop a data task a report lists as its own input. The draft queries itself.

    The dropped id is removed from `depends_on` too. Leaving it would look like
    a dependency on a task that is no longer in the plan.
    """
    hinted = {dep for task in tasks if task.kind == "agent" and task.name == "report" for dep in task.depends_on}
    if not hinted:
        return list(tasks)
    dropped = {
        task.id for task in tasks
        if task.kind == "agent" and task.name == "data" and task.id in hinted
    }
    kept: list[PlanTask] = []
    for task in tasks:
        if task.id in dropped:
            continue
        deps = [dep for dep in task.depends_on if dep not in dropped]
        if deps != task.depends_on:
            task = replace(task, depends_on=deps)
        kept.append(task)
    return kept


# A chart request is recognised in code as well as by the planner: the planner sometimes drops
# `chart` when the sentence is phrased as a comparison ("对比…，用柱状图"), and then the answer
# has numbers but no picture. A whole report (report task) draws its own charts.
_CHART_ASK = re.compile(r"饼图|折线图|柱状图|柱形图|条形图|曲线图|趋势图|占比图|面积图|散点图|图表|画.{0,8}图|做.{0,8}图|\b(chart|plot|graph)\b", re.I)


def _normalize_data_contract(tasks: list[PlanTask], message: str = "") -> list[PlanTask]:
    """Fill the deterministic delivery mode on every planned data task."""
    wants_chart = bool(_CHART_ASK.search(message or "")) and not any(
        task.kind == "agent" and task.name == "report" for task in tasks
    )
    data = [task for task in tasks if task.kind == "agent" and task.name == "data"]
    only_data = len(tasks) == 1 and len(data) == 1
    data_ids = {task.id for task in data}
    normalized: list[PlanTask] = []
    for task in tasks:
        if task.id not in data_ids:
            normalized.append(task)
            continue
        has_downstream = any(task.id in other.depends_on for other in tasks)
        payload = dict(task.input)
        if payload.get("chart") or wants_chart:
            payload["chart"] = True
        else:
            payload.pop("chart", None)
        payload["deliver"] = "answer" if only_data and not task.depends_on and not has_downstream else "data"
        columns = payload.get("columns", payload.get("required_columns"))
        if isinstance(columns, list):
            payload["columns"] = [str(column).strip() for column in columns if str(column).strip()]
        else:
            payload["columns"] = []
        normalized.append(replace(task, input=payload, depends_on=list(task.depends_on)))
    return normalized


def graph_error(tasks: list[PlanTask]) -> str | None:
    """A dependency must name a task in this plan, and the edges must be acyclic."""
    known = {task.id for task in tasks}
    missing = [
        f"{task.id} -> {dep}"
        for task in tasks
        for dep in task.depends_on
        if dep not in known
    ]
    if missing:
        return "depends_on points at an unknown task: " + ", ".join(missing)
    by_id = {task.id: task for task in tasks}
    visiting: set[str] = set()
    visited: set[str] = set()

    def walk(task_id: str) -> bool:
        if task_id in visiting:
            return True
        if task_id in visited:
            return False
        visiting.add(task_id)
        for dep in by_id[task_id].depends_on:
            if walk(dep):
                return True
        visiting.remove(task_id)
        visited.add(task_id)
        return False

    for task_id in by_id:
        if walk(task_id):
            return "depends_on contains a cycle"
    return None


def legal_names() -> frozenset[str]:
    """Agent names the planner is allowed to write, plus every tool schema name."""
    names = set(AGENT_NAMES) | set(AGENT_ALIASES)
    for schema in all_schemas():
        function = schema.get("function") if isinstance(schema, dict) else None
        if isinstance(function, dict) and function.get("name"):
            names.add(str(function["name"]))
    return frozenset(names)


def _has_cycle(ids: list[str], dependencies: dict[str, list[str]]) -> bool:
    """Iterative Kahn. A node left with an inbound edge is part of a cycle."""
    indegree = {task_id: 0 for task_id in ids}
    outgoing: dict[str, list[str]] = {task_id: [] for task_id in ids}
    for task_id in ids:
        for dep in dependencies.get(task_id, []):
            if dep not in indegree:
                continue
            indegree[task_id] += 1
            outgoing[dep].append(task_id)
    ready = [task_id for task_id, degree in indegree.items() if degree == 0]
    seen = 0
    while ready:
        current = ready.pop()
        seen += 1
        for child in outgoing[current]:
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
    return seen != len(ids)


def inspect_plan(raw: Any, *, names: frozenset[str] | None = None) -> list[PlanIssue]:
    """Every problem in this plan. Nothing is returned early once `tasks` is a list.

    A fence is not a problem: `parse_json_loose` has already removed it. An unparseable
    body never reaches here. `tasks` not being an array, and a cycle, are fatal. A bad
    task, an unknown name, or a missing field is reported and can be dropped later.
    """
    allowed = names if names is not None else legal_names()
    if not isinstance(raw, dict):
        return [PlanIssue("invalid_json", "输出不是合法 JSON 对象", fatal=True)]
    items = raw.get("tasks")
    if not isinstance(items, list):
        return [PlanIssue("tasks_not_array", "tasks 必须是数组", fatal=True)]

    issues: list[PlanIssue] = []
    ids: list[str] = []
    seen: set[str] = set()
    dependencies: dict[str, list[str]] = {}
    for index, item in enumerate(items):
        label = f"tasks[{index}]"
        if not isinstance(item, dict):
            issues.append(PlanIssue("incomplete", f"{label} 不是对象"))
            continue
        task_id = item.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            issues.append(PlanIssue("incomplete", f"{label} 缺少 id"))
            task_id = ""
        else:
            task_id = task_id.strip()
            if task_id in seen:
                issues.append(PlanIssue("duplicate_id", f"id {task_id!r} 重复", task_id=task_id))
            else:
                seen.add(task_id)
                ids.append(task_id)
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            issues.append(PlanIssue("incomplete", f"{label} 缺少 name", task_id=task_id or None))
        elif name.strip() not in allowed:
            issues.append(PlanIssue(
                "unknown_name",
                f"任务 {task_id or label} 的 name {name.strip()!r} 不是已注册的代理或工具",
                task_id=task_id or None,
            ))
        if "kind" in item and item.get("kind") not in ("", "agent", "tool"):
            issues.append(PlanIssue(
                "invalid_kind",
                f"任务 {task_id or label} 的 kind 只能是 agent、tool，或者不写",
                task_id=task_id or None,
            ))
        if "input" not in item or not isinstance(item.get("input"), dict):
            issues.append(PlanIssue(
                "missing_input", f"任务 {task_id or label} 缺少 input 对象", task_id=task_id or None,
            ))
        raw_deps = item.get("depends_on") if "depends_on" in item else None
        clean: list[str] = []
        if not isinstance(raw_deps, list):
            issues.append(PlanIssue(
                "missing_depends_on",
                f"任务 {task_id or label} 缺少 depends_on 数组",
                task_id=task_id or None,
            ))
        else:
            bad_dep = False
            for dep in raw_deps:
                if not isinstance(dep, str) or not dep.strip():
                    bad_dep = True
                    continue
                clean.append(dep.strip())
            if bad_dep:
                issues.append(PlanIssue(
                    "missing_depends_on",
                    f"任务 {task_id or label} 的 depends_on 含有空值或非字符串",
                    task_id=task_id or None,
                ))
        if task_id and task_id in ids and task_id not in dependencies:
            dependencies[task_id] = clean
    known = set(ids)
    for task_id, deps in dependencies.items():
        for dep in deps:
            if dep not in known:
                issues.append(PlanIssue(
                    "unknown_dependency",
                    f"任务 {task_id} 的 depends_on 指向不存在的任务 {dep}",
                    task_id=task_id,
                ))
    if ids and _has_cycle(ids, dependencies):
        issues.append(PlanIssue("plan_cycle", "depends_on 成环", fatal=True))
    return issues


def _failed_task(task_id: str, name: str, error: str, *, kind: str) -> dict[str, Any]:
    return {
        "id": task_id,
        "kind": "agent" if kind == "agent" else "tool",
        "name": name,
        "status": "failed",
        "ok": False,
        "error": error,
        "payload": {},
    }


def executable_tasks(
    raw: dict[str, Any], *, names: frozenset[str] | None = None,
) -> tuple[list[PlanTask], dict[str, int], list[dict[str, Any]]]:
    """Keep tasks that can run. Unknown names become failure envelopes.

    A task whose dependency was dropped becomes a failure envelope too, so the
    answer can say that step did not run. Missing `input` becomes `{}` and a
    missing `depends_on` becomes `[]` only when the task itself is kept.
    """
    allowed = names if names is not None else legal_names()
    items = raw.get("tasks") if isinstance(raw, dict) else None
    dropped = {
        "unknown_agent": 0, "unknown_tool": 0, "duplicate_id": 0, "incomplete": 0, "dangling": 0,
    }
    if not isinstance(items, list):
        return [], dropped, []
    seen: set[str] = set()
    rejected: list[dict[str, Any]] = []
    parsed: list[PlanTask] = []
    for item in items:
        if not isinstance(item, dict):
            dropped["incomplete"] += 1
            continue
        task_id = item.get("id")
        name = item.get("name")
        if not isinstance(task_id, str) or not task_id.strip():
            dropped["incomplete"] += 1
            continue
        if not isinstance(name, str) or not name.strip():
            dropped["incomplete"] += 1
            continue
        task_id = task_id.strip()
        name = name.strip()
        if task_id in seen:
            dropped["duplicate_id"] += 1
            continue
        if name not in allowed:
            kind = "agent" if name.endswith("_agent") or item.get("kind") == "agent" else "tool"
            if kind == "agent":
                dropped["unknown_agent"] += 1
            else:
                dropped["unknown_tool"] += 1
            rejected.append(_failed_task(task_id, name, UNKNOWN_TOOL_ERROR, kind=kind))
            continue
        agent = AGENT_ALIASES.get(name) or (name if name in AGENT_NAMES else None)
        if agent is not None:
            kind, name = "agent", agent
        else:
            kind = "tool"
        payload = item.get("input") if isinstance(item.get("input"), dict) else {}
        raw_deps = item.get("depends_on")
        if isinstance(raw_deps, list):
            deps = [dep.strip() for dep in raw_deps if isinstance(dep, str) and dep.strip()]
        else:
            deps = []
        seen.add(task_id)
        parsed.append(PlanTask(
            id=task_id, kind=kind, name=name, input=dict(payload), depends_on=deps,
            title=_short_title(item.get("title")),
        ))
    kept = parsed
    while True:
        present = {task.id for task in kept}
        dangling = [task for task in kept if any(dep not in present for dep in task.depends_on)]
        if not dangling:
            break
        dropped["dangling"] += len(dangling)
        for task in dangling:
            rejected.append(_failed_task(task.id, task.name, DANGLING_TASK_ERROR, kind=task.kind))
        gone = {task.id for task in dangling}
        kept = [task for task in kept if task.id not in gone]
    return _one_po(kept), dropped, rejected


def _followup(kind: str, issues: list[PlanIssue], previous: str, *, truncated: bool) -> str:
    """The next user turn. A cut-off reply asks for a shorter plan, not a rewrite."""
    if truncated:
        head = (
            "上一次输出被长度截断，没有写完。不要把同样长的计划再写一遍。"
            "请精简：只保留这一轮必须做的任务，JSON 要短。只返回一个 JSON 对象，不要解释。"
        )
    elif kind == "degrade":
        head = (
            "上面的计划改了两轮仍然不能执行。请降级：只保留这一轮必须做的、名字合法的任务，"
            "去掉不存在的工具和代理，拆掉成环的依赖。计划要短。只返回一个 JSON 对象，不要解释。"
        )
    else:
        return _repair_note(issues, previous)
    lines = "\n".join(f"- {issue.message}" for issue in issues)
    shown = previous.strip() or "（空）"
    return f"{head}\n{lines}\n\n上一次输出：\n{shown[:6000]}"


def _repair_note(issues: list[PlanIssue], previous: str) -> str:
    lines = "\n".join(f"- {issue.message}" for issue in issues)
    shown = previous.strip() or "（空）"
    return (
        "上一次输出不能执行。下面是全部问题，请一次改完。只返回一个 JSON 对象，不要解释。\n"
        f"{lines}\n\n"
        "上一次输出：\n"
        f"{shown[:6000]}"
    )


def reject_plan(tasks: list[PlanTask], unknown_ids: set[str]) -> tuple[str, str] | None:
    """Message and a stable code. None when the graph can be dispatched."""
    message = graph_error(tasks)
    if message is None:
        return None
    if "cycle" in message:
        return message, "plan_cycle"
    known = {task.id for task in tasks}
    missing = {dep for task in tasks for dep in task.depends_on if dep not in known}
    if missing & unknown_ids:
        return message, "plan_depends_on_unknown_agent"
    return message, "plan_unknown_dependency"


def ready_wave(tasks: list[PlanTask], finished: set[str]) -> list[PlanTask]:
    """Tasks whose dependencies are all finished. An unknown dependency is not finished."""
    return [
        task for task in tasks
        if task.id not in finished and all(dep in finished for dep in task.depends_on)
    ]

async def make_plan(
    llm: Any,
    *,
    message: str,
    attachments: list[str],
    history: list[dict[str, Any]],
    open_po: bool,
    folded_through: int = 0,
    db: Database | None = None,
    run_id: str | None = None,
    memory: str | None = None,
    checkpoint: Callable[
        [list[PlanTask], list[dict[str, Any]], str | None, dict[str, str] | None],
        dict[str, Any],
    ] | None = None,
) -> PlanDraft:
    """生成本轮计划：修复一次、简化一次、再修复一次，合计最多四轮。

    循环依赖、非法 JSON 或截断仍未解决时，把计划记为不可用，交给父任务回答。
    未知工具作为失败结果保留，回答不得声称这些任务已经执行。
    """
    user = (
        f"=== 未完成采购单 ===\n{'有' if open_po else '无'}\n\n"
        f"=== 附件 ===\n{', '.join(attachments) or '（无）'}\n\n"
        f"=== 最近对话 ===\n{_history_block(history, folded_through, db=db, run_id=run_id)}\n\n"
        f"=== 消息 ===\n{message[:2000] or '（无文字）'}"
    )
    step_id = None
    if db is not None and run_id:
        step = db.insert_step(run_id, StepType.MODEL, step_name(StepType.MODEL, None), {"purpose": "orchestrator.plan"})
        step_id = None if step is None else step["id"]
    messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
    system = attach(plan_system(), memory or "")
    parsed: dict[str, Any] | None = None
    issues: list[PlanIssue] = []
    previous = ""
    repairs = 0
    caught: Exception | None = None
    code: str | None = None
    unusable = False
    try:
        for attempt in range(PLAN_ATTEMPTS):
            if attempt:
                from ..llm.context import bind_call_context
                from ..resilience.decision import content_repair

                with bind_call_context(db=db, run_id=run_id, step_id=step_id, purpose="orchestrator.plan"):
                    action = "简化" if PLAN_FOLLOWUPS[attempt - 1] == "degrade" else "修复"
                    content_repair(f"PLAN {action}", remaining=PLAN_ATTEMPTS - attempt)
            repairs = attempt
            truncated = False
            try:
                result = await model_calls.qwen_json_async(
                    system=system, messages=messages, schema=plan_schema(), temperature=0, client=llm,
                    db=db, run_id=run_id, step_id=step_id, purpose="orchestrator.plan",
                )
                truncated = model_calls.last_finish_reason() == "length"
            except ModelOutputError as err:
                parsed = None
                previous = err.raw or str(err)
                truncated = err.finish_reason == "length" or model_calls.last_finish_reason() == "length"
                if truncated:
                    issues = [PlanIssue("plan_truncated", "输出被长度截断", fatal=True)]
                else:
                    from ..llm.json_check import invalid_json_message

                    issues = [PlanIssue("invalid_json", invalid_json_message(err), fatal=True)]
            else:
                if isinstance(result, dict):
                    parsed = result
                    previous = json.dumps(result, ensure_ascii=False)
                    issues = inspect_plan(result)
                else:
                    parsed = None
                    previous = str(result)
                    issues = [PlanIssue("invalid_json", "输出不是合法 JSON 对象", fatal=True)]
            if not issues or attempt == PLAN_ATTEMPTS - 1:
                break
            messages.append({"role": "assistant", "content": previous[:6000] or "（空）"})
            messages.append({"role": "user", "content": _followup(
                PLAN_FOLLOWUPS[attempt], issues, previous, truncated=truncated and parsed is None,
            )})
        fatal = next((issue for issue in issues if issue.fatal), None)
        if fatal is not None:
            code = fatal.code
            unusable = True
    except Exception as err:
        caught = err
    tasks: list[PlanTask] = []
    rejected: list[dict[str, Any]] = []
    dropped: dict[str, int] | None = None
    note: str | None = None
    mentions = company_mentions_from(parsed)
    refers = refers_to_current_from(parsed)
    declined: dict[str, str] | None = None
    if caught is None and not unusable and parsed is not None:
        tasks, notes, rejected = executable_tasks(parsed)
        tasks = scheduled(tasks)
        tasks = _normalize_data_contract(tasks, message)
        routed = route_missing_contract_file(tasks, message, attachments, declined_from(parsed))
        if routed is not None:
            tasks, declined = routed
            tasks = _normalize_data_contract(tasks, message)
        dropped = _present_drops(notes)
        problem = graph_error(tasks)
        if problem is not None:
            code = "plan_cycle" if "cycle" in problem else "plan_unknown_dependency"
            unusable = True
            tasks = []
            rejected = []
            declined = None
        elif declined is None and not tasks:
            declined = declined_from(parsed)
    elif caught is None and parsed is None:
        code = code or "invalid_json"
        unusable = True
    if unusable:
        note = PLAN_UNUSABLE_NOTE
        tasks = []
        rejected = []
        declined = None
        if db is not None and run_id:
            db.record_plan_failure(run_id, {
                "code": code,
                "message": note,
                "issues": [
                    {"code": issue.code, "message": issue.message, "task_id": issue.task_id}
                    for issue in issues
                ],
            })
    if db is not None and run_id and step_id:
        body: dict[str, Any] = {"tasks": [task.as_dict() for task in tasks]}
        if dropped:
            body["dropped"] = dropped
        if rejected:
            body["rejected"] = rejected
        if repairs:
            body["repairs"] = repairs
        body["company_mentions"] = mentions
        body["refers_to_current"] = refers
        if declined:
            body["declined"] = declined
        issue_body = [
            {"code": issue.code, "message": issue.message, "task_id": issue.task_id}
            for issue in issues
        ]
        saved = None
        if checkpoint is not None and caught is None:
            saved = checkpoint(tasks, rejected, note, declined)
        failed = caught is not None or unusable
        db.finish_step(
            step_id,
            StepStatus.FAILED if failed else StepStatus.SUCCEEDED,
            None if failed else body,
            None if not failed else {
                "message": str(caught) if caught is not None else note,
                **({} if code is None else {"code": code}),
                **body,
                **({"issues": issue_body} if issue_body else {}),
            },
            saved,
        )
    if caught is not None:
        raise caught
    return PlanDraft(
        tasks=tasks, rejected=rejected, unusable=unusable, note=note,
        company_mentions=mentions, refers_to_current=refers, declined=declined,
    )


def _history_block(
    history: list[dict[str, Any]], folded_through: int = 0, *,
    db: Database | None = None, run_id: str | None = None,
) -> str:
    """Turns still outside the summary. Folded lines stay in the summary, not here."""
    lines: list[str] = []
    for message in prompt_turns(history, folded_through, db=db, run_id=run_id):
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        content = str(message.get("content") or "").strip()
        if content:
            lines.append(f"{role}: {content[:1500]}")
    return "\n".join(lines) or "（无）"
