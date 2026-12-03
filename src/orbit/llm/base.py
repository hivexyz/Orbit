"""模型决策接口、错误契约和按协程隔离的用量。"""

from abc import ABC, abstractmethod
from contextvars import ContextVar
from typing import Any

from orbit.domain.models import Action, ModelUsage, TaskRequest
from orbit.domain.tokens import estimate_tokens


class PlanningError(Exception):
    def __init__(self, message: str, code: str = "PLANNING_ERROR", retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class Planner(ABC):
    _usage: ContextVar[ModelUsage | None] = ContextVar("orbit_model_usage", default=None)

    def reset_usage(self) -> None:
        self._usage.set(None)

    def usage(self) -> ModelUsage | None:
        return self._usage.get()

    def output_reservation(self) -> int:
        return 1500

    def input_estimate(
        self, request: TaskRequest, catalog: dict[str, Any], history: list[dict[str, Any]]
    ) -> int:
        return (
            estimate_tokens(
                {"request": request.model_dump(), "catalog": catalog, "history": history}
            )
            + 512
        )

    @abstractmethod
    async def next_action(
        self,
        request: TaskRequest,
        catalog: dict[str, Any],
        history: list[dict[str, Any]],
    ) -> Action: ...

    async def close(self) -> None:
        return None
