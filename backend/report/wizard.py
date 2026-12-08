"""在子进程里跑模型写的一小段分析代码，收回它算出的洞察。

算术由这段代码决定。进程只提供行和预先装好的名字（pd、pandas、np、numpy、
math、statistics、json、collections、re、datetime），禁止片段自己 import，也禁止私有名字，超时就停。
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from typing import Any

_BANNED = frozenset({
    "exec", "eval", "open", "compile", "__import__", "input", "breakpoint",
    "getattr", "setattr", "delattr", "globals", "locals", "vars", "dir",
    "help", "exit", "quit", "memoryview", "bytearray", "bytes",
})
_BANNED_NODES = (
    ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.ClassDef,
    ast.With, ast.AsyncWith, ast.AsyncFunctionDef, ast.Await,
)
_MAX_CODE = 6_000
_MAX_INSIGHTS = 12
_TIMEOUT = 5

# 子进程是隔离的。受限 builtins 放在这里：就算前面的语法检查漏了，片段也调不到 import。
# exec 只用一份字典当 globals。函数体按定义时的 globals 找名字；另传一份 locals 时，
# 预置的 pd 会落在函数看不见的地方，跑起来就是 NameError。
_RUNNER = r"""
import json, sys
import math, statistics, collections, re, datetime
import numpy as np
import pandas as pd
data = json.loads(sys.stdin.read() or "{}")
safe = {
    "abs": abs, "min": min, "max": max, "sum": sum, "len": len, "range": range,
    "enumerate": enumerate, "round": round, "sorted": sorted, "zip": zip,
    "map": map, "filter": filter, "list": list, "dict": dict, "set": set, "tuple": tuple,
    "str": str, "int": int, "float": float, "bool": bool, "isinstance": isinstance,
    "any": any, "all": all, "reversed": reversed, "callable": callable, "next": next,
}
namespace = {
    "__builtins__": safe,
    "datasets": data.get("datasets") or [],
    "insights": [],
    "math": math, "statistics": statistics, "json": json,
    "collections": collections, "re": re, "datetime": datetime,
    "pd": pd, "pandas": pd, "np": np, "numpy": np,
}
try:
    exec(data.get("code") or "", namespace)
    fn = namespace.get("analyze")
    insights = fn(namespace["datasets"]) if callable(fn) else namespace.get("insights")
    json.dump({"ok": True, "insights": insights}, sys.stdout)
except Exception as err:
    json.dump({"ok": False, "error": f"{type(err).__name__}: {err}"[:300]}, sys.stdout)
"""


def reject_code(code: str) -> str | None:
    """拒绝这段代码的原因。只对行做算术时返回 None。"""
    if not isinstance(code, str) or not code.strip():
        return "no code"
    if len(code) > _MAX_CODE:
        return "code is too long"
    try:
        tree = ast.parse(code)
    except SyntaxError as err:
        return f"syntax error: {err.msg}"
    for node in ast.walk(tree):
        if isinstance(node, _BANNED_NODES):
            return "imports and private runtime access are not allowed"
        if isinstance(node, ast.Name) and (node.id in _BANNED or node.id.startswith("_")):
            return f"name is not allowed: {node.id}"
        if isinstance(node, ast.Attribute) and str(node.attr).startswith("_"):
            return "private attributes are not allowed"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _BANNED:
            return f"call is not allowed: {node.func.id}"
    return None


def execute(code: str, datasets: list[dict[str, Any]]) -> dict[str, Any]:
    """绑定 datasets 后执行。返回片段写出的洞察，失败时带 error。"""
    reason = reject_code(code)
    if reason:
        return {"insights": [], "error": reason}
    payload = json.dumps({"code": code, "datasets": _plain(datasets)}, ensure_ascii=False, default=str)
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _RUNNER],
            input=payload, capture_output=True, text=True, timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return {"insights": [], "error": "analysis timed out"}
    if proc.returncode != 0:
        detail = (proc.stderr or "analysis failed").strip().split("\n", 1)[0][:300]
        return {"insights": [], "error": detail}
    try:
        raw = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        return {"insights": [], "error": "analysis did not return insights"}
    if not isinstance(raw, dict) or not raw.get("ok"):
        return {"insights": [], "error": str((raw or {}).get("error") or "analysis failed")[:300]}
    return {"insights": _insights(raw.get("insights")), "error": None}


def _plain(value: Any) -> Any:
    try:
        return json.loads(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return []


def _insights(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    kept: list[dict[str, Any]] = []
    for item in value[:_MAX_INSIGHTS]:
        if isinstance(item, str) and item.strip():
            kept.append({"title": item.strip()[:80], "detail": item.strip()[:500], "evidence": {}})
            continue
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:80]
        detail = str(item.get("detail") or "").strip()[:500]
        if not title and not detail:
            continue
        kept.append({"title": title, "detail": detail, "evidence": _plain(item.get("evidence"))})
    return kept
