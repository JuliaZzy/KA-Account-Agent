"""会话工具注册信息；执行由计划子任务与统一工具入口负责。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .run_names import StepType, step_name


@dataclass(frozen=True)
class Tool:
    """工具只声明参数、超时、副作用和幂等要求；恢复规则只来自 resilience。

    schema 提供给模型，恢复策略与内部执行细节不进入模型参数。
    """

    name: str
    description: str
    fn: Callable[..., dict[str, Any]]
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    requires_approval: bool = False
    side_effect: bool = False
    idempotency_required: bool = False
    timeout_seconds: int = 30
    display: str = ""

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    def __init__(self, tools: list[Tool]) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            step_name(StepType.TOOL, tool.name)
            if tool.name in self._tools:
                raise ValueError(f"Tool {tool.name} already registered")
            self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        tool = self.find(name)
        if tool is None:
            raise ValueError(f"Tool {name} not found")
        return tool

    def find(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def tools(self) -> list[Tool]:
        return list(self._tools.values())

    def schemas(self) -> list[dict[str, Any]]:
        return [tool.schema() for tool in self._tools.values()]