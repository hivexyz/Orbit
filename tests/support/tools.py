"""可控工具与轨迹替身，每个测试独立创建。"""

import asyncio
from typing import Any

from orbit.config.models import ToolConfig
from orbit.domain.models import ToolResult
from orbit.tools.base import Tool


class RecordingTrace:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def append_event(self, task_id, event_type, payload, **fields):
        self.events.append(
            {"task_id": task_id, "event_type": event_type, "payload": payload, **fields}
        )


class StubTool(Tool):
    def __init__(self, config=None, results=None, delay=0):
        super().__init__(
            config or ToolConfig(name="sample", kind="builtin", description="测试工具")
        )
        self.results = results or [ToolResult(ok=True, output={"value": 42})]
        self.delay = delay
        self.calls: list[dict[str, Any]] = []
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def execute(self, payload):
        self.calls.append(payload)
        self.started.set()
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            return self.results[min(len(self.calls) - 1, len(self.results) - 1)].model_copy(
                deep=True
            )
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
