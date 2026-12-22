"""V2 接入、trace、学习、发布与分发 API：管理端与接入组件端分离鉴权。"""

import re
import shlex
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import Field

from orbit.application.team_service import TeamService
from orbit.domain.learning import (
    AgentInstallation,
    BindingCreate,
    BindingUpdate,
    DeliveryAck,
    EventBatch,
    FeedbackSubmission,
    InstallationProbe,
    InstallationRegistration,
    InstallationSkillsUpdate,
    RollbackRequest,
    RunReceipt,
    RunRegistration,
    SkillImport,
    SkillPolicyUpdate,
)
from orbit.domain.models import Model, Principal
from orbit.domain.orchestration import (
    RemoteCompletionReport,
    RemoteHeartbeat,
    RemoteProgressReport,
)
from orbit.domain.team import TeamError


class InstallationToggle(Model):
    enabled: bool


class PublishRequest(Model):
    user_verified: bool = False


class RejectRequest(Model):
    reason: str = Field(default="", max_length=4000)


class SyncRequest(Model):
    active_run_ids: list[str] = Field(default_factory=list, max_length=128)


def _public_installation(record: Any) -> dict[str, Any]:
    return record.model_dump(exclude={"owner"})


PROFILE_NAMES = {
    "claude-code": "profile.json",
    "trae-cli": "trae-profile.json",
    "codex-cli": "codex-profile.json",
}


def _is_windows_path(value: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", value)) or "\\" in value


def _join_remote_path(directory: str, filename: str, windows: bool) -> str:
    if windows:
        return directory.rstrip("\\/") + "\\" + filename
    return directory.rstrip("/") + "/" + filename


def _quote_remote_arg(value: str, windows: bool) -> str:
    if windows:
        return '"' + value.replace('"', '""') + '"'
    return shlex.quote(value)


def _worker_command(record: AgentInstallation) -> dict[str, Any]:
    """生成在目标机器上重新拉起 worker 的命令；不重新下发 Token。"""
    config = record.config_state if isinstance(record.config_state, dict) else {}
    profile_value = config.get("profile_path")
    state_value = config.get("state_dir")
    profile_path = profile_value.strip() if isinstance(profile_value, str) else ""
    state_dir = state_value.strip() if isinstance(state_value, str) else ""
    windows = _is_windows_path(profile_path or state_dir)
    profile_name = PROFILE_NAMES.get(record.engine, "profile.json")
    if not profile_path:
        if state_dir:
            profile_path = _join_remote_path(state_dir, profile_name, windows)
        else:
            state_dir = "~/.orbit-install"
            profile_path = "~/.orbit-install/" + profile_name
    if not state_dir:
        separator = "\\" if windows else "/"
        state_dir = (
            profile_path.rsplit(separator, 1)[0]
            if separator in profile_path
            else "~/.orbit-install"
        )
    quoted_profile = _quote_remote_arg(profile_path, windows)
    quoted_state = _quote_remote_arg(state_dir, windows)
    command = (
        f"orbit supervise --detach --profile {quoted_profile} --name worker "
        f"--state-dir {quoted_state} -- work"
    )
    fallback = f"orbit work --profile {quoted_profile}"
    autostart = f"orbit service install --profile {quoted_profile} --role worker"
    note = "在目标机器执行；命令会以后台守护方式启动 worker，进程退出后自动重启。"
    if not record.enabled:
        note += "实例当前已断开/停用，请先在管理页启用后再执行。"
    return {
        "installation_id": record.id,
        "engine": record.engine,
        "profile": profile_path,
        "state_dir": state_dir,
        "command": command,
        "fallback_command": fallback,
        "autostart_command": autostart,
        "profile_path_known": bool(profile_value),
        "note": note,
    }


async def _skill_name(team: TeamService, owner: str, skill_id: str) -> str | None:
    try:
        asset = await team.store.asset(owner, "skill", skill_id)
        return str(asset.data.get("name") or "")
    except TeamError:
        return None


async def _installation_name(team: TeamService, owner: str, installation_id: str) -> str | None:
    try:
        record = await team.learning.store.installation(owner, installation_id)
        return record.name
    except TeamError:
        return None


async def _binding_payload(team: TeamService, owner: str, binding: Any) -> dict[str, Any]:
    data = binding.model_dump(exclude={"owner"})
    data["skill_name"] = await _skill_name(team, owner, binding.skill_id)
    data["installation_name"] = await _installation_name(team, owner, binding.installation_id)
    try:
        installation = await team.learning.store.installation(owner, binding.installation_id)
        data["installation_state"] = installation.connection_state
        data["installation_last_seen_at"] = installation.last_seen_at
    except TeamError:
        data["installation_state"] = None
        data["installation_last_seen_at"] = None
    authorized = True
    try:
        skill = await team.store.asset(owner, "skill", binding.skill_id)
        agent = await team.store.asset(owner, "agent", binding.agent_id)
        authorized = bool(
            skill.enabled and agent.enabled and binding.skill_id in agent.data.get("skills", [])
        )
    except TeamError:
        authorized = False
    data["authorized"] = authorized
    return data


async def _delivery_payload(team: TeamService, owner: str, job: Any) -> dict[str, Any]:
    data = job.model_dump(exclude={"owner"})
    data["skill_name"] = await _skill_name(team, owner, job.skill_id)
    data["installation_name"] = await _installation_name(team, owner, job.installation_id)
    try:
        binding = await team.learning.store.binding(owner, job.binding_id)
        data["update_policy"] = binding.update_policy
    except TeamError:
        data["update_policy"] = None
    return data


def install_learning_routes(app: Any, team: TeamService, principal: Any) -> None:
    def manager(request: Request, user: Annotated[Principal, Depends(principal)]) -> Principal:
        if team.auth.enabled and not any(
            item.name == user.name and item.manage_team for item in team.settings.auth.credentials
        ):
            raise HTTPException(403, "当前账号没有个人团队管理权限")
        origin = request.headers.get("origin")
        if origin and request.method not in {"GET", "HEAD"}:
            parsed = urlsplit(origin)
            if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
                raise HTTPException(403, "管理请求必须来自当前工作台")
        return user

    user_dep = Annotated[Principal, Depends(manager)]
    router = APIRouter(prefix="/v1/personal", tags=["learning"])

    @router.post("/installations", status_code=201)
    async def create_installation(
        value: InstallationRegistration, request: Request, user: user_dep
    ) -> dict[str, Any]:
        record, token, agent = await team.provision_installation(user.name, value)
        base = str(request.base_url).rstrip("/")
        if record.engine == "trae-cli":
            config_dir, skill_dir, profile = (
                "~/.trae",
                "~/.trae/skills",
                "~/.orbit-install/trae-profile.json",
            )
        elif record.engine == "codex-cli":
            config_dir, skill_dir, profile = (
                "~/.codex",
                "~/.agents/skills",
                "~/.orbit-install/codex-profile.json",
            )
        else:
            config_dir, skill_dir, profile = (
                "~/.claude",
                "~/.claude/skills",
                "~/.orbit-install/profile.json",
            )
        command = " ".join(
            [
                "orbit install",
                f"--server {shlex.quote(base)}",
                f"--token {shlex.quote(token)}",
                f"--installation-id {shlex.quote(record.id)}",
                f"--engine {shlex.quote(record.engine)}",
                f"--config-dir {config_dir}",
                f"--skill-dir {skill_dir}",
                "--state-dir ~/.orbit-install",
                f"--profile {profile}",
                "--start-worker",
                "--start-sync",
            ]
        )
        return {
            "installation": _public_installation(record),
            "agent": agent.model_dump(exclude={"owner"}),
            "token": token,
            "install_command": command,
        }

    @router.get("/installations")
    async def list_installations(user: user_dep) -> dict[str, Any]:
        records = await team.learning.store.installations(user.name)
        return {"installations": [_public_installation(record) for record in records]}

    @router.get("/installations/{installation_id}")
    async def get_installation(installation_id: str, user: user_dep) -> dict[str, Any]:
        record = await team.learning.store.installation(user.name, installation_id)
        bindings = await team.learning.store.bindings(user.name, installation_id=installation_id)
        jobs = await team.learning.store.delivery_jobs(user.name, installation_id=installation_id)
        return {
            "installation": _public_installation(record),
            "bindings": [await _binding_payload(team, user.name, item) for item in bindings],
            "deliveries": [await _delivery_payload(team, user.name, item) for item in jobs],
        }

    @router.post("/installations/{installation_id}/worker-command")
    async def worker_command(installation_id: str, user: user_dep) -> dict[str, Any]:
        record = await team.learning.store.installation(user.name, installation_id)
        return _worker_command(record)

    @router.delete("/installations/{installation_id}")
    async def delete_installation(installation_id: str, user: user_dep) -> dict[str, Any]:
        record = await team.learning.delete_installation(user.name, installation_id)
        await team.changed(user.name)
        return {"deleted": True, "id": record.id, "name": record.name}

    @router.put("/installations/{installation_id}/enabled")
    async def toggle_installation(
        installation_id: str, value: InstallationToggle, user: user_dep
    ) -> dict[str, Any]:
        record = await team.learning.set_installation_enabled(
            user.name, installation_id, value.enabled
        )
        return _public_installation(record)

    @router.post("/installations/{installation_id}/skills", status_code=201)
    async def create_binding(
        installation_id: str, value: BindingCreate, user: user_dep
    ) -> dict[str, Any]:
        binding = await team.learning.create_binding(user.name, installation_id, value)
        return await _binding_payload(team, user.name, binding)

    @router.put("/installations/{installation_id}/skills")
    async def set_installation_skills(
        installation_id: str, value: InstallationSkillsUpdate, user: user_dep
    ) -> dict[str, Any]:
        agent = await team.set_installation_skills(user.name, installation_id, value)
        record = await team.learning.store.installation(user.name, installation_id)
        return {
            "installation": _public_installation(record),
            "agent": agent.model_dump(exclude={"owner"}),
        }

    @router.put("/bindings/{binding_id}")
    async def update_binding(
        binding_id: str, value: BindingUpdate, user: user_dep
    ) -> dict[str, Any]:
        binding = await team.learning.update_binding(user.name, binding_id, value)
        return await _binding_payload(team, user.name, binding)

    @router.delete("/installations/{installation_id}/skills/{skill_id}")
    async def delete_binding(installation_id: str, skill_id: str, user: user_dep) -> dict[str, Any]:
        binding = await team.learning.store.binding_by_key(user.name, installation_id, skill_id)
        if binding is None:
            raise TeamError("BINDING_NOT_FOUND", "安装关系不存在", 404)
        removed = await team.learning.remove_binding(user.name, binding.id)
        return await _binding_payload(team, user.name, removed)

    @router.get("/bindings")
    async def list_bindings(user: user_dep, installation_id: str | None = None) -> dict[str, Any]:
        records = await team.learning.store.bindings(user.name, installation_id=installation_id)
        return {"bindings": [await _binding_payload(team, user.name, item) for item in records]}

    @router.get("/deliveries")
    async def list_deliveries(user: user_dep, installation_id: str | None = None) -> dict[str, Any]:
        jobs = await team.learning.store.delivery_jobs(
            user.name, installation_id=installation_id, limit=500
        )
        return {"deliveries": [await _delivery_payload(team, user.name, item) for item in jobs]}

    @router.post("/deliveries/{job_id}/retry")
    async def retry_delivery(job_id: str, user: user_dep) -> dict[str, Any]:
        job = await team.learning.retry_delivery(user.name, job_id)
        return await _delivery_payload(team, user.name, job)

    @router.get("/runs")
    async def list_runs(
        user: user_dep,
        installation_id: str | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 100,
    ) -> dict[str, Any]:
        records = await team.learning.store.runs(
            user.name, installation_id=installation_id, limit=limit
        )
        result = []
        for record in records:
            payload = record.model_dump(exclude={"owner"})
            payload["installation_name"] = await _installation_name(
                team, user.name, record.installation_id
            )
            result.append(payload)
        return {"runs": result}

    @router.get("/runs/{run_id}")
    async def get_run(run_id: str, user: user_dep) -> dict[str, Any]:
        run = await team.learning.store.run(user.name, run_id)
        events = await team.learning.store.events(user.name, run_id, limit=1000)
        feedback = await team.learning.store.feedbacks(user.name, run_id)
        payload = run.model_dump(exclude={"owner"})
        payload["installation_name"] = await _installation_name(
            team, user.name, run.installation_id
        )
        payload["events"] = [event.model_dump() for event in events]
        payload["feedback"] = [item.model_dump(exclude={"owner"}) for item in feedback]
        return payload

    @router.post("/runs/{run_id}/feedback", status_code=201)
    async def add_feedback(
        run_id: str, value: FeedbackSubmission, user: user_dep
    ) -> dict[str, Any]:
        feedback = await team.learning.add_feedback(user.name, run_id, value)
        return feedback.model_dump(exclude={"owner"})

    @router.get("/learning/jobs")
    async def list_learning_jobs(user: user_dep) -> dict[str, Any]:
        records = await team.learning.store.jobs(user.name)
        return {"jobs": [record.model_dump(exclude={"owner"}) for record in records]}

    @router.get("/candidates")
    async def list_candidates(
        user: user_dep,
        skill_id: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        records = await team.learning.store.candidates(user.name, skill_id=skill_id, status=status)
        result = []
        for record in records:
            payload = record.model_dump(exclude={"owner"})
            payload["skill_name"] = await _skill_name(team, user.name, record.skill_id)
            result.append(payload)
        return {"candidates": result}

    @router.get("/candidates/{candidate_id}")
    async def get_candidate(candidate_id: str, user: user_dep) -> dict[str, Any]:
        record = await team.learning.store.candidate(user.name, candidate_id)
        payload = record.model_dump(exclude={"owner"})
        payload["skill_name"] = await _skill_name(team, user.name, record.skill_id)
        return payload

    @router.post("/candidates/{candidate_id}/verify")
    async def verify_candidate(candidate_id: str, user: user_dep) -> dict[str, Any]:
        record = await team.learning.verify_candidate(user.name, candidate_id)
        return record.model_dump(exclude={"owner"})

    @router.post("/candidates/{candidate_id}/publish")
    async def publish_candidate(
        candidate_id: str, value: PublishRequest, user: user_dep
    ) -> dict[str, Any]:
        record = await team.learning.attempt_publish_candidate(
            user.name, candidate_id, manual=True, user_verified=value.user_verified
        )
        return record.model_dump(exclude={"owner"})

    @router.post("/candidates/{candidate_id}/remerge")
    async def remerge_candidate(candidate_id: str, user: user_dep) -> dict[str, Any]:
        record = await team.learning.remerge_candidate(user.name, candidate_id)
        return record.model_dump(exclude={"owner"})

    @router.post("/candidates/{candidate_id}/reject")
    async def reject_candidate(
        candidate_id: str, value: RejectRequest, user: user_dep
    ) -> dict[str, Any]:
        record = await team.learning.reject_candidate(user.name, candidate_id, value.reason)
        return record.model_dump(exclude={"owner"})

    @router.get("/skills/{skill_id}/releases")
    async def list_releases(skill_id: str, user: user_dep) -> dict[str, Any]:
        state = await team.learning.store.skill_state(user.name, skill_id)
        releases = await team.learning.store.releases(user.name, skill_id)
        previous_content: str | None = None
        payload: list[dict[str, Any]] = []
        from orbit.application.skill_packages import unified_diff

        for release in releases:
            item = release.model_dump(exclude={"owner", "files"})
            item["is_current"] = release.id == state.current_release_id
            if previous_content is None:
                item["diff_from_previous"] = ""
            else:
                item["diff_from_previous"] = unified_diff(
                    previous_content, release.content, release.name
                )
            previous_content = release.content
            payload.append(item)
        return {
            "state": state.model_dump(exclude={"owner"}),
            "releases": payload,
            "skill_name": await _skill_name(team, user.name, skill_id),
        }

    @router.put("/skills/{skill_id}/policy")
    async def update_skill_policy(
        skill_id: str, value: SkillPolicyUpdate, user: user_dep
    ) -> dict[str, Any]:
        state = await team.learning.update_skill_policy(user.name, skill_id, value)
        return state.model_dump(exclude={"owner"})

    @router.get("/skills/{skill_id}/evaluation")
    async def evaluation_summary(skill_id: str, user: user_dep) -> dict[str, Any]:
        return await team.learning.evaluation_summary(user.name, skill_id)

    @router.post("/skills/{skill_id}/rollback")
    async def rollback_skill(
        skill_id: str, value: RollbackRequest, user: user_dep
    ) -> dict[str, Any]:
        release = await team.learning.rollback_release(user.name, skill_id, value)
        return release.model_dump(exclude={"owner", "files"})

    app.include_router(router)

    # ------------------------------------------------------------ 接入组件 API

    async def installation_auth(
        authorization: Annotated[str | None, Header()] = None,
    ) -> Any:
        token = None
        if authorization:
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() == "bearer":
                token = value
        try:
            return await team.learning.authenticate_installation(token)
        except TeamError as exc:
            raise HTTPException(
                exc.status,
                str(exc),
                headers={"WWW-Authenticate": "Bearer"} if exc.status == 401 else None,
            ) from exc

    installation_dep = Annotated[Any, Depends(installation_auth)]
    component = APIRouter(prefix="/v1/installations", tags=["installations"])

    def ensure_scope(installation: Any, installation_id: str) -> None:
        if installation.id != installation_id:
            raise HTTPException(403, "接入凭据与实例路径不匹配")

    @component.get("/{installation_id}/probe")
    async def probe_nonce(installation_id: str, installation: installation_dep) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        return await team.learning.issue_probe(installation.owner, installation_id)

    @component.post("/{installation_id}/probe")
    async def complete_probe(
        installation_id: str, value: InstallationProbe, installation: installation_dep
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        record = await team.learning.complete_probe(installation, value)
        return {"ok": True, "installation": _public_installation(record)}

    @component.post("/{installation_id}/runs", status_code=201)
    async def register_run(
        installation_id: str, value: RunRegistration, installation: installation_dep
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        run = await team.learning.create_run(installation, value)
        return run.model_dump(exclude={"owner"})

    @component.post("/{installation_id}/runs/{run_id}/events")
    async def upload_events(
        installation_id: str,
        run_id: str,
        value: EventBatch,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        result = await team.learning.append_events(installation, run_id, value)
        result["run"] = result["run"].model_dump(exclude={"owner"})
        return result

    @component.post("/{installation_id}/runs/{run_id}/receipt")
    async def upload_receipt(
        installation_id: str,
        run_id: str,
        value: RunReceipt,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        run, finalized = await team.learning.record_receipt(installation, run_id, value)
        return {"run": run.model_dump(exclude={"owner"}), "finalized": finalized}

    @component.post("/{installation_id}/sync")
    async def sync_installation(
        installation_id: str,
        value: SyncRequest,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        return await team.learning.sync(installation, active_run_ids=value.active_run_ids)

    @component.post("/{installation_id}/executions/claim")
    async def claim_execution(
        installation_id: str, installation: installation_dep
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        return {"execution": await team.claim_external_execution(installation)}

    @component.post("/{installation_id}/executions/{job_id}/progress")
    async def report_execution_progress(
        installation_id: str,
        job_id: str,
        value: RemoteProgressReport,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        return await team.record_remote_progress(installation, job_id, value)

    @component.post("/{installation_id}/executions/{job_id}/heartbeat")
    async def heartbeat_execution(
        installation_id: str,
        job_id: str,
        value: RemoteHeartbeat,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        return await team.heartbeat_remote_execution(installation, job_id, value)

    @component.post("/{installation_id}/executions/{job_id}/complete")
    async def complete_execution(
        installation_id: str,
        job_id: str,
        value: RemoteCompletionReport,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        record = await team.complete_remote_execution(installation, job_id, value)
        return {"ok": True, "job_id": record.id, "status": record.status}

    @component.get("/{installation_id}/deliveries/{job_id}/package")
    async def download_delivery(
        installation_id: str, job_id: str, installation: installation_dep
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        return await team.learning.download_package(installation, job_id)

    @component.post("/{installation_id}/deliveries/{job_id}/ack")
    async def ack_delivery(
        installation_id: str,
        job_id: str,
        value: DeliveryAck,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        result = await team.learning.ack_delivery(installation, job_id, value)
        result["job"] = result["job"].model_dump(exclude={"owner"})
        result["binding"] = result["binding"].model_dump(exclude={"owner"})
        return result

    @component.post("/{installation_id}/bindings/{binding_id}/revoke-ack")
    async def ack_revocation(
        installation_id: str, binding_id: str, installation: installation_dep
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        binding = await team.learning.ack_revocation(installation, binding_id)
        return binding.model_dump(exclude={"owner"})

    @component.post("/{installation_id}/import-skill", status_code=201)
    async def import_skill(
        installation_id: str,
        value: SkillImport,
        installation: installation_dep,
    ) -> dict[str, Any]:
        ensure_scope(installation, installation_id)
        result = await team.learning.import_skill(installation, value)
        await team.changed(installation.owner)
        return result

    app.include_router(component)
