"""HTTP 层负责认证、输入边界和响应映射，任务执行交给独立服务。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field

from orbit import __version__
from orbit.application.service import TaskService
from orbit.application.team_service import TeamService
from orbit.config.settings import Settings
from orbit.domain.models import Model, Principal, TaskRecord, TaskRequest, TaskStatus
from orbit.entrypoints.learning import install_learning_routes
from orbit.entrypoints.middleware import BodyLimitMiddleware
from orbit.entrypoints.sessions import install_session_routes
from orbit.entrypoints.team import install_team_routes
from orbit.security.exceptions import AccessDenied
from orbit.skills.models import SkillError
from orbit.skills.resources import read_resource
from orbit.storage.sqlite import IdempotencyConflict, QueueFull


class FeedbackRequest(Model):
    accepted: bool
    comment: str = Field(default="", max_length=4000)


def create_app(settings: Settings, *, service: TaskService | None = None) -> FastAPI:
    runtime = service or TaskService(settings)
    team = TeamService(
        settings,
        runtime.auth,
        runtime.registry,
        runtime.redactor,
        runtime.harness.runtime.model,
        execution_slots=runtime.harness._slots,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await runtime.start()
        app.state.service = runtime
        try:
            await team.start()
            app.state.team = team
            yield
        finally:
            await team.stop()
            await runtime.stop()

    app = FastAPI(title="Orbit", version=__version__, lifespan=lifespan)
    app.add_middleware(
        BodyLimitMiddleware,
        max_bytes=settings.runtime.max_request_bytes,
        timeout_seconds=settings.runtime.request_timeout_seconds,
        path_limits={
            "/import-skill": settings.learning.max_package_bytes * 2 + 65536,
            "/skills/upload": settings.learning.max_package_bytes * 2 + 65536,
        },
    )

    def principal(
        request: Request, authorization: Annotated[str | None, Header()] = None
    ) -> Principal:
        if not runtime.auth.enabled:
            host = request.client.host if request.client else ""
            if host not in {"127.0.0.1", "::1", "testclient"}:
                raise HTTPException(403, "未启用认证时仅允许本机访问")
        token = None
        if authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() == "bearer":
                token = value
        try:
            return runtime.auth.authenticate(token)
        except AccessDenied as exc:
            raise HTTPException(401, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc

    install_session_routes(app, runtime.harness, principal)
    install_team_routes(app, team, principal)
    install_learning_routes(app, team, principal)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/readyz")
    async def ready() -> dict[str, str]:
        if not runtime.ready:
            raise HTTPException(503, "任务服务未就绪")
        await runtime.store.counts()
        return {"status": "ready"}

    @app.get("/v1/catalog")
    async def catalog(user: Annotated[Principal, Depends(principal)]) -> dict:
        return runtime.catalog(user)

    @app.get("/v1/skills")
    async def skills(user: Annotated[Principal, Depends(principal)]) -> dict:
        return {"skills": runtime.agent.skill_runtime.visible(user, explicit=True)}

    @app.get("/v1/skills/{name}")
    async def skill_info(name: str, user: Annotated[Principal, Depends(principal)]) -> dict:
        if name not in {
            entry["name"] for entry in runtime.agent.skill_runtime.visible(user, explicit=True)
        }:
            raise HTTPException(404, "Skill 不存在")
        try:
            active = await asyncio.to_thread(runtime.agent.skills.activate, name)
            return runtime.redactor.redact(active.model_dump(mode="json"))
        except SkillError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/v1/skills/{name}/resources")
    async def skill_resource(
        name: str,
        path: str,
        user: Annotated[Principal, Depends(principal)],
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=16384)] = 4096,
    ) -> dict:
        if name not in {
            entry["name"] for entry in runtime.agent.skill_runtime.visible(user, explicit=True)
        }:
            raise HTTPException(404, "Skill 不存在")
        try:
            definition = runtime.agent.skills.get(name)
            result = await asyncio.to_thread(
                read_resource,
                definition.root,
                path,
                runtime.settings.skills.max_file_bytes,
                offset=offset,
                limit=limit,
            )
            return runtime.redactor.redact(result)
        except SkillError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/v1/tasks", response_model=TaskRecord, status_code=202)
    async def submit(
        request: TaskRequest,
        user: Annotated[Principal, Depends(principal)],
        response: Response,
        idempotency_key: Annotated[str | None, Header()] = None,
    ) -> TaskRecord:
        try:
            record, created = await runtime.submit(user, request, idempotency_key)
        except IdempotencyConflict as exc:
            raise HTTPException(409, "相同 Idempotency-Key 已用于不同请求") from exc
        except QueueFull as exc:
            raise HTTPException(429, "任务队列已满", headers={"Retry-After": "1"}) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(503, "任务服务未就绪") from exc
        response.headers["Location"] = f"/v1/tasks/{record.task_id}"
        response.headers["Idempotency-Replayed"] = str(not created).lower()
        return record

    @app.get("/v1/tasks")
    async def list_tasks(
        user: Annotated[Principal, Depends(principal)],
        limit: Annotated[int, Query(ge=1, le=100)] = 50,
        before: str | None = None,
        status: TaskStatus | None = None,
    ) -> dict:
        try:
            records = await runtime.store.list_tasks(
                user.name, limit=limit, before=before, status=status
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {
            "tasks": [record.model_dump(mode="json") for record in records],
            "next_cursor": records[-1].task_id if len(records) == limit else None,
        }

    @app.get("/v1/tasks/{task_id}", response_model=TaskRecord)
    async def get_task(task_id: str, user: Annotated[Principal, Depends(principal)]) -> TaskRecord:
        record = await runtime.store.get(task_id, user.name)
        if record is None:
            raise HTTPException(404, "任务不存在")
        return record

    @app.post("/v1/tasks/{task_id}/cancel", response_model=TaskRecord)
    async def cancel(task_id: str, user: Annotated[Principal, Depends(principal)]) -> TaskRecord:
        record = await runtime.cancel(task_id, user.name)
        if record is None:
            raise HTTPException(404, "任务不存在")
        return record

    @app.get("/v1/tasks/{task_id}/trace")
    async def trace(
        task_id: str,
        user: Annotated[Principal, Depends(principal)],
        after: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=1000)] = 100,
        format: Annotated[str, Query(pattern="^(json|jsonl)$")] = "json",
    ) -> Response:
        if await runtime.store.get(task_id, user.name) is None:
            raise HTTPException(404, "任务不存在")
        events = await runtime.store.events(task_id, after, limit)
        data = [event.model_dump(mode="json") for event in events]
        cursor = events[-1].sequence if events else after
        if format == "jsonl":
            return Response(
                "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in data),
                media_type="application/x-ndjson",
                headers={"X-Next-Sequence": str(cursor)},
            )
        return JSONResponse({"events": data, "next_sequence": cursor})

    @app.get("/v1/tasks/{task_id}/evidence")
    async def evidence_manifest(
        task_id: str,
        user: Annotated[Principal, Depends(principal)],
        after: str = "",
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> dict:
        if await runtime.store.get(task_id, user.name) is None:
            raise HTTPException(404, "任务不存在")
        entries = await runtime.store.list_evidence(task_id, after, limit)
        return {
            "evidence": [entry.model_dump(exclude={"excerpt"}) for entry in entries],
            "next_cursor": entries[-1].evidence_id if len(entries) == limit else None,
        }

    @app.get("/v1/tasks/{task_id}/evidence/{evidence_id}")
    async def read_evidence(
        task_id: str,
        evidence_id: str,
        user: Annotated[Principal, Depends(principal)],
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=4096)] = 2048,
    ) -> dict:
        if await runtime.store.get(task_id, user.name) is None:
            raise HTTPException(404, "任务不存在")
        stored = await runtime.store.get_evidence(task_id, evidence_id)
        if stored is None:
            raise HTTPException(404, "证据不存在")
        metadata, output = stored
        text = json.dumps(output, ensure_ascii=False)
        return {
            "evidence": metadata.model_dump(),
            "content": text[offset : offset + limit],
            "total_chars": len(text),
            "next_offset": offset + limit if offset + limit < len(text) else None,
        }

    @app.put("/v1/tasks/{task_id}/feedback", status_code=204)
    async def feedback(
        task_id: str, body: FeedbackRequest, user: Annotated[Principal, Depends(principal)]
    ) -> Response:
        record = await runtime.store.get(task_id, user.name)
        if record is None:
            raise HTTPException(404, "任务不存在")
        if record.status in {TaskStatus.PENDING, TaskStatus.RUNNING}:
            raise HTTPException(409, "任务结束后才能提交反馈")
        await runtime.store.add_feedback(task_id, user.name, body.accepted, body.comment)
        return Response(status_code=204)

    @app.get("/v1/metrics")
    async def metrics(user: Annotated[Principal, Depends(principal)]) -> Response:
        # 当前指标只汇总调用方可见任务，避免跨调用方暴露任务数量。
        records = await runtime.store.owner_counts(user.name)
        text = (
            "# HELP orbit_tasks_total Persisted tasks by status.\n# TYPE orbit_tasks_total gauge\n"
        )
        text += "".join(
            f'orbit_tasks_total{{status="{status}"}} {count}\n'
            for status, count in sorted(records.items())
        )
        return Response(text, media_type="text/plain; version=0.0.4")

    return app
