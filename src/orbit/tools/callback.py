"""应用工具回调获得调用身份与进度接口，不能通过回调上下文扩大权限。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from orbit.config.models import ToolConfig
from orbit.domain.models import ToolResult
from orbit.tools.base import Tool


@dataclass(frozen=True)
class ToolInvocation:
    session_id: str
    turn_id: str
    call_id: str
    progress: Callable[[str, dict[str, Any]], Awaitable[None]]
    admit_retry: Callable[[], Awaitable[bool]] | None = None

    def check_cancelled(self) -> None:
        task = asyncio.current_task()
        if task and task.cancelling():
            raise asyncio.CancelledError


Callback = Callable[[dict[str, Any], ToolInvocation], Awaitable[ToolResult | Any]]


class CallbackTool(Tool):
    def __init__(self, config: ToolConfig, callback: Callback) -> None:
        super().__init__(config)
        self.callback = callback

    async def invoke(self, arguments: dict[str, Any], context: ToolInvocation) -> ToolResult:
        context.check_cancelled()
        result = await self.callback(arguments, context)
        return result if isinstance(result, ToolResult) else ToolResult(ok=True, output=result)

    async def execute(self, payload: dict[str, Any]) -> ToolResult:
        # 原有单任务入口提供有限上下文，仍复用相同回调；没有会话进度通道。
        async def progress(message: str, data: dict[str, Any]) -> None:
            return None

        return await self.invoke(payload, ToolInvocation("", "", "", progress))
