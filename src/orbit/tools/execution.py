"""执行放置由宿主提供；外部 CLI 后端失败时禁止回退到宿主执行。"""

from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from orbit.domain.models import ToolResult
from orbit.tools.base import Tool
from orbit.tools.callback import CallbackTool, ToolInvocation


class ExecutionBackend(Protocol):
    def capabilities(self) -> dict[str, str]: ...

    async def execute(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        invocation: ToolInvocation | None,
    ) -> ToolResult: ...


class LocalExecutionBackend:
    def capabilities(self) -> dict[str, str]:
        return {"cli": "host", "callbacks": "host", "isolation": "none"}

    async def execute(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        invocation: ToolInvocation | None,
    ) -> ToolResult:
        if isinstance(tool, CallbackTool) and invocation:
            return await tool.invoke(arguments, invocation)
        return await tool.execute(arguments)


ExternalExecutor = Callable[[Tool, dict[str, Any], ToolInvocation | None], Awaitable[ToolResult]]


class ExternalCLIBackend:
    """宿主注入容器/远程执行适配；适配器自行实施环境隔离和凭据交付。"""

    def __init__(self, executor: ExternalExecutor) -> None:
        self.executor = executor
        self.host = LocalExecutionBackend()

    def capabilities(self) -> dict[str, str]:
        return {"cli": "external_adapter", "callbacks": "host", "isolation": "adapter_owned"}

    async def execute(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        invocation: ToolInvocation | None,
    ) -> ToolResult:
        if tool.config.kind == "cli":
            # 失败直接交给上层记录；绝不调用原工具在宿主重试。
            return await self.executor(tool, arguments, invocation)
        return await self.host.execute(tool, arguments, invocation)
