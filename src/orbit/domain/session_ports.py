"""会话运行时使用存储协议，核心执行器不依赖 SQLite。"""

from collections.abc import Callable
from typing import Any, Protocol

from orbit.domain.harness import (
    AgentDefinition,
    FamilyUsage,
    HarnessEvent,
    SessionRecord,
    TurnLimits,
    TurnRecord,
)
from orbit.domain.models import Action, Principal, ToolResult


class SessionExtensions(Protocol):
    def definitions(self, session: SessionRecord) -> list[dict[str, Any]]: ...

    def permission(self, name: str) -> str: ...

    async def execute(self, session: SessionRecord, action: Action, call_id: str) -> ToolResult: ...


class SessionStorage(Protocol):
    async def update(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        mutation: Callable[[SessionRecord], tuple[str, dict[str, Any]] | None],
    ) -> SessionRecord | None: ...
    async def family_budget(self, session: SessionRecord) -> tuple[TurnLimits, FamilyUsage]: ...
    async def register_agent(self, owner: str, definition: AgentDefinition) -> None: ...

    async def create(self, principal: Principal, definition: AgentDefinition) -> SessionRecord: ...

    async def get(self, session_id: str, owner: str) -> SessionRecord: ...

    async def list_sessions(self, owner: str, limit: int = 100) -> list[SessionRecord]: ...

    async def submit(
        self,
        session_id: str,
        owner: str,
        submission_id: str,
        text: str,
        inputs: dict[str, Any],
    ) -> tuple[TurnRecord, bool]: ...

    async def save(
        self,
        session: SessionRecord,
        kind: str,
        data: dict[str, Any],
        *,
        control: tuple[str, str] | None = None,
    ) -> bool: ...

    async def control_seen(self, session_id: str, owner: str, key: str, payload: str) -> bool: ...

    async def get_turn(self, session_id: str, owner: str, turn_id: str) -> TurnRecord: ...

    async def events(
        self,
        session_id: str,
        owner: str,
        after: int = 0,
        limit: int = 100,
    ) -> list[HarnessEvent]: ...

    async def append_event(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        kind: str,
        data: dict[str, Any],
    ) -> None: ...

    async def recover(self) -> list[tuple[str, str]]: ...
