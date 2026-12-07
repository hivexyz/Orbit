"""执行层依赖的接口契约，存储适配器通过结构化协议实现它们。"""

from typing import Any, Protocol

from orbit.domain.models import Evidence


class TraceSink(Protocol):
    async def append_event(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        step: int = 0,
        call_id: str | None = None,
        skill: str | None = None,
        workflow: str | None = None,
        tool: str | None = None,
    ) -> None: ...


class EvidenceSink(Protocol):
    async def put_evidence(self, task_id: str, evidence: Evidence, output: Any) -> None: ...
    async def get_evidence(self, task_id: str, evidence_id: str) -> tuple[Evidence, Any] | None: ...
