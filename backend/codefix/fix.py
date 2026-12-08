"""跑一段产物，失败了再请模型修。最多跑三次。

人看到的是最后一次没跑通的内容和报错。解析重试成功的尝试不进这里。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any

from ..llm import calls as model_calls
from ..llm.json_check import JSON_REPAIRS
from ..resilience import classify, hands_off_to_worker
from ..resilience.attempts import MAX_ATTEMPTS
from ..resilience.decision import content_repair
from .prompt import CODE_FIX_PROMPT

_CODE_FENCE = re.compile(r"```(?:python|sql|json)?[ \t]*\n(.*?)```", re.DOTALL)
_FENCE_LANG = {"sql": "sql", "chart": "json", "code": "python"}


def parse_code_fix(text: str) -> str:
    """只取第一个代码块。后面的说明不进入要执行的内容。"""
    match = _CODE_FENCE.search(text or "")
    if match is None or not match.group(1).strip():
        raise ValueError("INVALID_OUTPUT: no code block")
    return match.group(1).strip("\n")


async def with_reflection_async(
    llm: Any, *, kind: str, first: str,
    run: Callable[[str], Awaitable[tuple[bool, Any, str | None, str]]],
    trace: Any | None = None,
) -> tuple[Any, list[dict[str, str]]]:
    """先跑 first。失败就修一次再跑，最多三次。修完跑通就不再留下失败记录。"""
    current = first
    attempts: list[dict[str, str]] = []
    for index in range(MAX_ATTEMPTS):
        if index:
            content_repair("代码执行结果修复", remaining=MAX_ATTEMPTS - index, kind="quality_gate")
        ok, value, error, output = await run(current)
        attempts.append({
            "kind": kind,
            "artifact": current,
            "error": error or "",
            "output": output or "",
        })
        if ok:
            return value, []
        if index == MAX_ATTEMPTS - 1:
            break
        revised = await _revise_async(
            llm, kind=kind, artifact=current, error=error or "", output=output or "", trace=trace,
        )
        if not revised:
            break
        current = revised
    return None, attempts


def format_failures(attempts: list[dict[str, str]]) -> str:
    """最后一次没跑通的内容和报错，交给人接手。重试已经成功的不进这里。"""
    if not attempts:
        return ""
    last = attempts[-1]
    kind = last.get("kind") or "output"
    lines = [f"{kind} 没有跑通，需要人工处理。", f"报错：{last.get('error') or '未知'}"]
    output = (last.get("output") or "").strip()
    if output:
        lines.append(f"输出：{output[:500]}")
    lines.append(f"最后一次内容：{(last.get('artifact') or '')[:800]}")
    return "\n".join(lines)

def _ledger(trace: Any | None) -> dict[str, Any]:
    db = getattr(trace, "db", None)
    run_id = getattr(trace, "run_id", None)
    step_id = getattr(trace, "step_id", None)
    if db is None or not run_id or not step_id:
        return {}
    return {"db": db, "run_id": run_id, "step_id": step_id, "purpose": "code.fix"}


async def _revise_async(
    llm: Any, *, kind: str, artifact: str, error: str, output: str, trace: Any | None = None,
) -> str:
    """修一次失败的内容。在已经跑着的事件循环里调用，不再另开循环。"""
    system = CODE_FIX_PROMPT.format(
        kind=kind,
        code=(artifact or "（无）")[:6000],
        error=(error or "（无）")[:1500],
        stdout=(output or "（无）")[:1500],
    )
    lang = _FENCE_LANG.get(kind, "python")
    messages = [{"role": "user", "content": f"按错误信息修复这一次失败的内容。只输出一个 ```{lang} 代码块，不要解释。"}]
    pending = list(messages)
    text = ""
    for attempt in range(JSON_REPAIRS + 1):
        try:
            text = await model_calls.deepseek_text_async(
                system=system, messages=pending, temperature=0, client=llm, **_ledger(trace),
            )
            return parse_code_fix(text)
        except ValueError as err:
            if attempt == JSON_REPAIRS:
                return ""
            pending = [
                *pending,
                {"role": "assistant", "content": text[:6000] or "（空）"},
                {"role": "user", "content": f"上一次没有可用的代码块（{err}）。只输出一个 ```{lang} 代码块，不要解释。"},
            ]
        except Exception as exc:
            if hands_off_to_worker(classify(exc)):
                raise
            return ""
    return ""
