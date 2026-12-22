"""个人工作台与管理 API；管理员能力不进入员工工具目录。"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from orbit.application.team_service import TeamService
from orbit.domain.models import Model, Principal
from orbit.domain.team import (
    AssetKind,
    AssetToggle,
    EmployeeConfig,
    McpRegistration,
    McpToolPolicy,
    SkillEdit,
    SkillRegistration,
    TeamError,
    TeamSubmission,
)
from orbit.skills.models import SkillError


class TeamReply(Model):
    interaction_id: str
    request_id: str = Field(min_length=1, max_length=128)
    decision: Literal["allow_once", "allow_session", "deny", "answer"]
    answer: str | None = Field(default=None, max_length=16000)


def install_team_routes(
    app: FastAPI, team: TeamService, principal: Callable[..., Principal]
) -> None:
    def manager(request: Request, user: Annotated[Principal, Depends(principal)]) -> Principal:
        if team.auth.enabled and not any(
            item.name == user.name and item.manage_team for item in team.settings.auth.credentials
        ):
            raise HTTPException(403, "当前账号没有个人团队管理权限")
        # 浏览器写请求必须来自同源；Bearer 不借用员工身份，也不接受跨站配置更改。
        origin = request.headers.get("origin")
        if origin and request.method not in {"GET", "HEAD"}:
            parsed = urlsplit(origin)
            if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
                raise HTTPException(403, "管理请求必须来自当前工作台")
        return user

    user_dep = Annotated[Principal, Depends(manager)]
    router = APIRouter(prefix="/v1/personal", tags=["personal-team"])

    @app.exception_handler(TeamError)
    async def team_error(request: Request, error: TeamError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status, content={"code": error.code, "detail": str(error)}
        )

    @router.get("/inventory")
    async def inventory(
        user: user_dep, bootstrap: Annotated[bool, Query()] = True
    ) -> dict[str, Any]:
        if bootstrap:
            await team.bootstrap(user.name)
        return await team.assets.inventory(user.name)

    @router.post("/team/enable")
    async def enable_team(user: user_dep) -> dict[str, Any]:
        """按需启用个人助理团队；仅接入外部 Agent 的用户不会自动创建默认员工。"""
        await team.bootstrap(user.name)
        await team.changed(user.name)
        return await team.assets.inventory(user.name)

    @router.get("/status")
    async def status(user: user_dep) -> dict[str, Any]:
        return {
            "user": user.name,
            "model": team.settings.planner.model,
            "model_configured": team.settings.planner.kind == "openai",
        }

    @router.post("/skills", status_code=201)
    async def register_skill(value: SkillRegistration, user: user_dep) -> dict:
        try:
            record = await team.assets.register_skill(user.name, value.path)
        except (OSError, SkillError) as exc:
            raise TeamError(
                "SKILL_INVALID", "Skill 目录不可读取或格式无效，请检查 SKILL.md"
            ) from exc
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.post("/skills/upload", status_code=201)
    async def upload_skill(user: user_dep, files: Annotated[list[UploadFile], File(...)]) -> dict:
        entries: list[tuple[str, bytes]] = []
        total = 0
        limit = 4 * 1024 * 1024
        try:
            for item in files:
                content = await item.read(team.settings.skills.max_file_bytes + 1)
                if len(content) > team.settings.skills.max_file_bytes:
                    raise TeamError("SKILL_FILE_LIMIT", "Skill 文件超过大小上限")
                total += len(content)
                if total > limit:
                    raise TeamError("SKILL_FILE_LIMIT", "Skill 文件夹超过大小上限")
                entries.append((item.filename or "", content))
        finally:
            for item in files:
                await item.close()
        try:
            record = await team.assets.register_skill_files(user.name, entries)
        except (OSError, SkillError) as exc:
            raise TeamError("SKILL_INVALID", "Skill 文件夹或格式无效，请检查 SKILL.md") from exc
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.put("/skills/{asset_id}")
    async def edit_skill(asset_id: str, value: SkillEdit, user: user_dep) -> dict:
        try:
            record = await team.assets.edit_skill(user.name, asset_id, value)
        except (OSError, SkillError) as exc:
            raise TeamError(
                "SKILL_INVALID", "Skill 格式或资源校验失败，请检查名称与 frontmatter"
            ) from exc
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.post("/mcp", status_code=201)
    async def create_mcp(value: McpRegistration, user: user_dep) -> dict:
        record = await team.assets.save_connection(user.name, value)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.put("/mcp/{asset_id}")
    async def edit_mcp(asset_id: str, value: McpRegistration, user: user_dep) -> dict:
        record = await team.assets.save_connection(user.name, value, asset_id)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.post("/mcp/{asset_id}/test")
    async def test_mcp(asset_id: str, user: user_dep) -> dict:
        record = await team.assets.discover_connection(user.name, asset_id)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.put("/mcp/{asset_id}/tools")
    async def confirm_tools(asset_id: str, value: McpToolPolicy, user: user_dep) -> dict:
        record = await team.assets.confirm_tools(user.name, asset_id, value)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.post("/agents", status_code=201)
    async def create_agent(value: EmployeeConfig, user: user_dep) -> dict:
        record = await team.assets.save_employee(user.name, value)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.put("/agents/{asset_id}")
    async def edit_agent(asset_id: str, value: EmployeeConfig, user: user_dep) -> dict:
        record = await team.assets.save_employee(user.name, value, asset_id)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.delete("/agents/{asset_id}")
    async def delete_agent(
        asset_id: str, user: user_dep, revision: Annotated[int | None, Query(ge=1)] = None
    ) -> dict:
        record = await team.assets.delete_agent(user.name, asset_id, revision)
        await team.changed(user.name)
        return {"deleted": True, "id": record.id, "name": record.data.get("name", "")}

    @router.put("/assets/{kind}/{asset_id}/enabled")
    async def toggle(kind: AssetKind, asset_id: str, value: AssetToggle, user: user_dep) -> dict:
        record = await team.assets.toggle(user.name, kind, asset_id, value.revision, value.enabled)
        await team.changed(user.name)
        return record.model_dump(exclude={"owner"})

    @router.post("/messages", status_code=202)
    async def submit(value: TeamSubmission, user: user_dep) -> dict:
        record = await team.submit(user.name, value)
        return record.model_dump(exclude={"owner", "snapshot"})

    @router.get("/tasks")
    async def tasks(user: user_dep, limit: Annotated[int, Query(ge=1, le=200)] = 100) -> dict:
        records = await team.store.jobs(user.name, limit)
        return {
            "tasks": [
                {
                    **record.model_dump(exclude={"owner", "snapshot"}),
                    "agent_name": record.snapshot["agent"]["data"]["name"],
                }
                for record in records
            ]
        }

    @router.get("/tasks/{task_id}")
    async def task(task_id: str, user: user_dep) -> dict:
        return await team.detail(user.name, task_id)

    @router.post("/tasks/{task_id}/cancel")
    async def cancel(task_id: str, user: user_dep) -> dict:
        record = await team.cancel(user.name, task_id)
        return record.model_dump(exclude={"owner", "snapshot"})

    @router.post("/tasks/{task_id}/resume")
    async def resume(task_id: str, user: user_dep) -> dict:
        record = await team.resume(user.name, task_id)
        return record.model_dump(exclude={"owner", "snapshot"})

    @router.post("/tasks/{task_id}/resume-external")
    async def resume_external(task_id: str, user: user_dep) -> dict:
        record = await team.resume_external(user.name, task_id)
        return record.model_dump(exclude={"owner", "snapshot"})

    @router.post("/tasks/{task_id}/reply", status_code=202)
    async def reply(task_id: str, value: TeamReply, user: user_dep) -> dict:
        await team.respond(
            user.name, task_id, value.interaction_id, value.request_id, value.decision, value.answer
        )
        return {"accepted": True}

    @router.get("/events")
    async def events(
        request: Request,
        user: user_dep,
        after: Annotated[int, Query(ge=0)] = 0,
        stream: bool = False,
    ) -> Any:
        if not stream:
            records = await team.store.events(user.name, after)
            return {
                "events": [item.model_dump(exclude={"owner"}) for item in records],
                "next_cursor": records[-1].cursor if records else after,
            }

        async def content() -> AsyncIterator[str]:
            cursor = after
            while not await request.is_disconnected():
                records = await team.store.events(user.name, cursor)
                for item in records:
                    cursor = item.cursor
                    data = json.dumps(item.model_dump(exclude={"owner"}), ensure_ascii=False)
                    yield f"id: {cursor}\nevent: {item.kind}\ndata: {data}\n\n"
                if not records:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            content(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    app.include_router(router)
    static = Path(__file__).resolve().parents[1] / "web"
    if static.is_dir():
        app.mount("/assets", StaticFiles(directory=static), name="personal-assets")

        @app.get("/", include_in_schema=False)
        @app.get("/manage/{section}", include_in_schema=False)
        async def page(section: str = "workbench") -> FileResponse:
            if section not in {
                "workbench",
                "skills",
                "mcp",
                "agents",
                "installations",
                "traces",
                "learning",
                "releases",
                "deliveries",
            }:
                raise HTTPException(404, "页面不存在")
            return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})
