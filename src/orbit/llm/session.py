"""会话模型接口；现有 Planner 可以作为适配器接入持久化运行时。"""

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from orbit.domain.harness import Generation, GenerationRequest, ModelStreamChunk
from orbit.domain.models import TaskRequest
from orbit.llm.base import Planner, PlanningError
from orbit.llm.rules import RulePlanner


class SessionModel(Protocol):
    async def generate(self, request: GenerationRequest) -> Generation: ...

    async def close(self) -> None: ...


@runtime_checkable
class StreamingSessionModel(Protocol):
    def stream(self, request: GenerationRequest) -> AsyncIterator[ModelStreamChunk]: ...


@runtime_checkable
class MeteredSessionModel(Protocol):
    def input_estimate(self, request: GenerationRequest) -> int: ...


@runtime_checkable
class AvailableSessionModel(Protocol):
    def available(self) -> bool: ...


class PlannerSessionModel:
    def __init__(self, planner: Planner) -> None:
        self.planner = planner

    def available(self) -> bool:
        return not isinstance(self.planner, RulePlanner)

    def input_estimate(self, request: GenerationRequest) -> int:
        return self.planner.input_estimate(
            TaskRequest(task=request.text, inputs=request.inputs),
            request.catalog,
            [{"agent_instructions": request.instructions}, *request.history],
        )

    async def generate(self, request: GenerationRequest) -> Generation:
        if isinstance(self.planner, RulePlanner):
            raise PlanningError(
                "Agent 会话需要配置模型，固定流程继续使用任务入口", "MODEL_REQUIRED"
            )
        history = [{"agent_instructions": request.instructions}, *request.history]
        if request.summary_only:
            history.append({"constraint": "执行预算耗尽，只能返回 final，总结成果和未完成事项"})
        self.planner.reset_usage()
        action = await self.planner.next_action(
            TaskRequest(task=request.text, inputs=request.inputs), request.catalog, history
        )
        return Generation(actions=[action], usage=self.planner.usage())

    async def close(self) -> None:
        await self.planner.close()
