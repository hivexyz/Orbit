"""会话 HTTP 接口；身份由宿主 API 注入，执行与 SDK 共用 Harness。"""

import json
from collections.abc import AsyncIterator, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import Field

from orbit.application.harness import Harness
from orbit.domain.harness import AgentDefinition, HarnessError
from orbit.domain.models import Model, Principal


class SessionCreate(Model):
    agent: str = Field(min_length=1, max_length=64)


class TurnCreate(Model):
    text: str = Field(min_length=1, max_length=32000)
    submission_id: str = Field(min_length=1, max_length=128)
    inputs: dict[str, Any] = Field(default_factory=dict)


class InteractionResponse(Model):
    turn_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)
    decision: Literal["allow_once", "allow_session", "deny", "answer"]
    answer: str | None = Field(default=None, max_length=4000)


class TurnControl(Model):
    turn_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=128)


class ControlKey(Model):
    request_id: str = Field(min_length=1, max_length=128)


class ScheduleCreate(ControlKey):
    text: str = Field(min_length=1, max_length=8000)
    due_at: str
    interval_seconds: int | None = Field(default=None, ge=60, le=31536000)
    max_runs: int = Field(default=1, ge=1, le=1000)


def install_session_routes(
    app: FastAPI,
    harness: Harness,
    principal: Callable[..., Principal],
) -> None:
    router = APIRouter(prefix="/v1", tags=["sessions"])

    def map_error(error: HarnessError) -> HTTPException:
        status = (
            429
            if error.code == "QUEUE_FULL"
            else (
                404
                if error.code.endswith("NOT_FOUND")
                else (
                    503
                    if error.code == "NOT_READY"
                    else 409
                    if error.code
                    in {
                        "AGENT_CONFLICT",
                        "SESSION_BUSY",
                        "STALE_STATE",
                        "STALE_TURN",
                        "STALE_INTERACTION",
                        "CONTROL_CONFLICT",
                        "POLICY_CHANGED",
                        "IDEMPOTENCY_CONFLICT",
                    }
                    else 422
                )
            )
        )
        return HTTPException(status, {"code": error.code, "message": str(error)})

    @router.post("/sessions/{session_id}/skills/{name}/activate")
    async def activate_skill(
        session_id: str,
        name: str,
        request: ControlKey,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            changed = await harness.activate_skill(session_id, user.name, name, request.request_id)
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/sessions/{session_id}/skills/{name}/deactivate")
    async def deactivate_skill(
        session_id: str,
        name: str,
        request: ControlKey,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            changed = await harness.deactivate_skill(
                session_id, user.name, name, request.request_id
            )
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.get("/harness")
    async def capabilities(user: Annotated[Principal, Depends(principal)]) -> dict:
        return {
            "implementation": "python",
            "execution": harness.runtime.dispatcher.backend.capabilities(),
            "features": [
                "sessions",
                "skills",
                "approvals",
                "event_replay",
                "shared_budgets",
                "subagents",
                "scheduling",
            ],
        }

    @router.get("/sessions/{session_id}/budget")
    async def budget(session_id: str, user: Annotated[Principal, Depends(principal)]) -> dict:
        try:
            record = await harness.store.get(session_id, user.name)
            limits, usage = await harness.store.family_budget(record)
            return {"limits": limits.model_dump(), "usage": usage.model_dump()}
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.post("/sessions/{session_id}/close")
    async def close(
        session_id: str, request: ControlKey, user: Annotated[Principal, Depends(principal)]
    ) -> dict:
        try:
            changed = await harness.close_session(session_id, user.name, request.request_id)
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.post("/sessions/{session_id}/grants/{grant_id}/revoke")
    async def revoke(
        session_id: str,
        grant_id: str,
        request: ControlKey,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            changed = await harness.revoke(session_id, user.name, grant_id, request.request_id)
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.post("/sessions/{session_id}/schedules", status_code=201)
    async def schedule(
        session_id: str, request: ScheduleCreate, user: Annotated[Principal, Depends(principal)]
    ) -> dict:
        try:
            result = await harness.schedule(
                session_id,
                user.name,
                request.text,
                request.due_at,
                request.request_id,
                interval_seconds=request.interval_seconds,
                max_runs=request.max_runs,
            )
            return result.model_dump(mode="json")
        except HarnessError as exc:
            raise map_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/sessions/{session_id}/schedules/{schedule_id}/cancel")
    async def cancel_schedule(
        session_id: str,
        schedule_id: str,
        request: ControlKey,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            changed = await harness.cancel_schedule(
                session_id, user.name, schedule_id, request.request_id
            )
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.post("/agents", status_code=201)
    async def register_agent(
        definition: AgentDefinition,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            agent = await harness.create_agent(user, definition)
            return {"name": agent.definition.name, "fingerprint": agent.definition.fingerprint}
        except HarnessError as exc:
            raise map_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/sessions", status_code=201)
    async def create_session(
        request: SessionCreate,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            definition = await harness.store.agent_definition(user.name, request.agent)
            agent = await harness.create_agent(user, definition)
            session = await agent.new_session()
            return (await session.state()).model_dump(mode="json", exclude={"history", "principal"})
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.get("/sessions")
    async def list_sessions(
        user: Annotated[Principal, Depends(principal)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> dict:
        sessions = await harness.store.list_sessions(user.name, limit)
        return {
            "sessions": [
                session.model_dump(mode="json", exclude={"history", "principal", "loaded_skills"})
                for session in sessions
            ]
        }

    @router.get("/sessions/{session_id}")
    async def state(session_id: str, user: Annotated[Principal, Depends(principal)]) -> dict:
        try:
            session = await harness.store.get(session_id, user.name)
            return session.model_dump(mode="json", exclude={"history", "principal"})
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.post("/sessions/{session_id}/turns", status_code=202)
    async def submit(
        session_id: str,
        request: TurnCreate,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            turn, created = await harness.submit(
                session_id,
                user.name,
                request.text,
                submission_id=request.submission_id,
                inputs=request.inputs,
            )
            return {"turn": turn.model_dump(mode="json"), "created": created}
        except HarnessError as exc:
            raise map_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/sessions/{session_id}/turns/{turn_id}")
    async def turn_state(
        session_id: str,
        turn_id: str,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            return (await harness.store.get_turn(session_id, user.name, turn_id)).model_dump(
                mode="json"
            )
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.post("/sessions/{session_id}/interactions/{interaction_id}/response", status_code=202)
    async def respond(
        session_id: str,
        interaction_id: str,
        request: InteractionResponse,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            changed = await harness.respond(
                session_id,
                user.name,
                request.turn_id,
                interaction_id,
                request.request_id,
                request.decision,
                request.answer,
            )
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/sessions/{session_id}/cancel")
    async def cancel(
        session_id: str,
        request: TurnControl,
        user: Annotated[Principal, Depends(principal)],
    ) -> dict:
        try:
            changed = await harness.cancel(
                session_id, user.name, request.turn_id, request.request_id
            )
            return {"accepted": True, "replayed": not changed}
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.get("/sessions/{session_id}/history")
    async def history(
        session_id: str,
        user: Annotated[Principal, Depends(principal)],
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
    ) -> dict:
        try:
            items = await harness.store.history(session_id, user.name, after, limit)
            return {
                "items": [item.model_dump(mode="json") for item in items],
                "next_cursor": items[-1].sequence if len(items) == limit else None,
            }
        except HarnessError as exc:
            raise map_error(exc) from exc

    @router.get("/sessions/{session_id}/events")
    async def events(
        session_id: str,
        user: Annotated[Principal, Depends(principal)],
        after: Annotated[int, Query(ge=0)] = 0,
        stream: bool = False,
    ) -> Any:
        try:
            session = await harness.session(session_id, user.name)
            if not stream:
                items = await harness.store.events(session_id, user.name, after, 100)
                return {
                    "events": [item.model_dump(mode="json") for item in items],
                    "next_cursor": items[-1].cursor if items else after,
                }

            async def content() -> AsyncIterator[str]:
                async for event in session.events(after):
                    data = json.dumps(event.model_dump(mode="json"), ensure_ascii=False)
                    yield f"id: {event.cursor}\nevent: {event.kind}\ndata: {data}\n\n"

            return StreamingResponse(
                content(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
            )
        except HarnessError as exc:
            raise map_error(exc) from exc

    app.include_router(router)
