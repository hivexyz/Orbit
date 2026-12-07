"""可扩展业务流程的输入、输出和完成契约。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from jsonschema import Draft202012Validator

from orbit.domain.models import ToolResult

if TYPE_CHECKING:
    from orbit.agent.context import ExecutionContext


class Workflow(ABC):
    name: str
    description: str
    required_tools: tuple[str, ...]
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] = {}

    @abstractmethod
    async def run(self, context: ExecutionContext, arguments: dict[str, Any]) -> ToolResult: ...

    def validate_completion(self, output: Any, arguments: dict[str, Any]) -> list[str]:
        """默认校验输出契约；业务 Workflow 可覆盖此方法增加任务完成条件。"""
        return (
            ["Workflow 输出不符合 schema"]
            if any(Draft202012Validator(self.output_schema).iter_errors(output))
            else []
        )
