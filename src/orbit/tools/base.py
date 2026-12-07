from abc import ABC, abstractmethod
from typing import Any

from jsonschema import Draft202012Validator

from orbit.config.models import ToolConfig
from orbit.domain.harness import HARNESS_TOOL_NAMES
from orbit.domain.models import ToolResult


class Tool(ABC):
    def __init__(self, config: ToolConfig) -> None:
        self.config = config
        self._validator = Draft202012Validator(config.input_schema)

    def validate(self, payload: dict[str, Any]) -> list[str]:
        # 不在错误信息里回显实际参数，避免 schema 异常泄露凭据或业务数据。
        return [
            f"参数 {'.'.join(map(str, error.path)) or '<root>'} 不符合 {error.validator} 约束"
            for error in Draft202012Validator(self.config.input_schema).iter_errors(payload)
        ]

    @abstractmethod
    async def execute(self, payload: dict[str, Any]) -> ToolResult:
        """后端只执行已经通过权限和 schema 校验的输入。"""


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        name = tool.config.name
        if name in HARNESS_TOOL_NAMES:
            raise ValueError(f"工具 {name} 与内置会话操作冲突")
        if name in self._tools:
            raise ValueError(f"工具 {name} 已注册")
        self._tools[name] = tool

    def get(self, name: str) -> Tool:
        return self._tools[name]

    def list(self) -> list[Tool]:
        return list(self._tools.values())
