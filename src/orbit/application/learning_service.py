"""V2 接入、trace 学习、Skill 发布与分发服务。

后台学习使用独立循环与额度，不占用前台员工执行槽；所有授权、发布和分发决定由
确定性代码执行，学习引擎只产生候选建议。
"""

import asyncio
import hashlib
import json
import logging
import secrets
import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from orbit.application.external_executor import resolve_workdir
from orbit.application.learning_engine import (
    HeuristicLearningEngine,
    LearningEngine,
    SessionModelLearningEngine,
)
from orbit.application.skill_packages import (
    apply_edit,
    build_package,
    files_from_directory,
    package_for_download,
    release_files,
    unified_diff,
)
from orbit.application.skill_validation import SkillValidator
from orbit.application.team_assets import TeamAssets
from orbit.config.settings import Settings
from orbit.domain.harness import digest, identifier
from orbit.domain.learning import (
    EXCLUDED_RUN_ORIGINS,
    SUPPORTED_ENGINES,
    TRACE_SCHEMA_VERSION,
    AgentInstallation,
    BindingCreate,
    BindingUpdate,
    CandidateValidation,
    DeliveryAck,
    DeliveryJob,
    EventBatch,
    ExternalRun,
    FeedbackSubmission,
    InstallationProbe,
    InstallationRegistration,
    LearningJob,
    LearningRequest,
    OutboxEvent,
    RollbackRequest,
    RunReceipt,
    RunRegistration,
    RunTraceEvent,
    SkillBinding,
    SkillCandidate,
    SkillImport,
    SkillPolicyUpdate,
    SkillRelease,
    SkillState,
    TaskFeedback,
    normalize_engine,
)
from orbit.domain.models import utc_now
from orbit.domain.team import TeamError, TeamJob
from orbit.llm.session import SessionModel
from orbit.security.redaction import Redactor
from orbit.skills.models import SkillError
from orbit.skills.package import decode_package_files, validate_relative_path
from orbit.skills.parser import parse_metadata, read_frontmatter
from orbit.storage.learning import LearningStore
from orbit.storage.team import TeamStore

log = logging.getLogger(__name__)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _changed(old: SkillBinding, new: SkillBinding) -> bool:
    return old.model_dump(exclude={"revision", "updated_at"}) != new.model_dump(
        exclude={"revision", "updated_at"}
    )


class LearningService:
    def __init__(
        self,
        settings: Settings,
        store: LearningStore,
        team_store: TeamStore,
        assets: TeamAssets,
        redactor: Redactor,
        *,
        engine: LearningEngine | None = None,
        validator: SkillValidator | None = None,
        model: SessionModel | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.team_store = team_store
        self.assets = assets
        self.redactor = redactor
        self.root = Path(settings.runtime.database + ".learning").resolve()
        if engine is not None:
            self.engine: LearningEngine = engine
        elif settings.learning.engine == "model" and model is not None:
            self.engine = SessionModelLearningEngine(model, fallback=HeuristicLearningEngine())
        else:
            self.engine = HeuristicLearningEngine()
        self.validator = validator or SkillValidator(settings, redactor)
        self._lock = asyncio.Lock()
        self._closed = True
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()

    # ------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        await self.store.initialize()
        await self.store.recover_running_jobs()
        self._closed = False
        if self.settings.learning.background_enabled:
            self._task = asyncio.create_task(self._loop(), name="orbit-learning")

    async def stop(self) -> None:
        self._closed = True
        self._wake.set()
        if self._task is not None:
            await self._task
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while not self._closed:
            self._wake.clear()
            try:
                await self.process_pending()
            except Exception:
                log.exception("集中学习后台循环异常")
            try:
                await asyncio.wait_for(
                    self._wake.wait(), timeout=self.settings.learning.poll_interval_seconds
                )
            except TimeoutError:
                pass

    async def process_pending(self) -> dict[str, int]:
        async with self._lock:
            settled = await self.sweep_incomplete()
            screened = await self.screen_outbox()
            processed = await self.process_jobs()
            return {"settled": settled, "screened": screened, "jobs_processed": processed}

    async def drain(self, max_cycles: int = 20) -> None:
        """测试与运维可显式排空队列；后台循环仍按配置周期运行。"""
        for _ in range(max_cycles):
            result = await self.process_pending()
            if not any(result.values()):
                return

    async def sweep_incomplete(self) -> int:
        cutoff = datetime.now(UTC) - timedelta(seconds=self.settings.learning.gap_timeout_seconds)
        count = await self.store.settle_incomplete_runs(cutoff)
        if count:
            self.wake()
        return count

    # ------------------------------------------------------------ 接入实例

    async def create_installation(
        self, owner: str, value: InstallationRegistration
    ) -> tuple[AgentInstallation, str]:
        agent_id = value.agent_id
        if agent_id is None:
            raise TeamError("AGENT_REQUIRED", "接入实例必须绑定一个 Agent", 422)
        engine = normalize_engine(value.engine)
        if engine not in SUPPORTED_ENGINES:
            raise TeamError(
                "ENGINE_UNSUPPORTED", f"执行引擎 {value.engine} 尚未通过兼容性验收", 422
            )
        agent = await self.team_store.asset(owner, "agent", agent_id)
        if not agent.enabled:
            raise TeamError("AGENT_DISABLED", "绑定的 Agent 已停用", 403)
        workdir: str | None = None
        if value.workdir:
            try:
                workdir = await asyncio.to_thread(resolve_workdir, value.workdir)
            except ValueError as exc:
                raise TeamError("WORKDIR_INVALID", str(exc), 422) from exc
        token = secrets.token_urlsafe(32)
        installation = AgentInstallation(
            owner=owner,
            name=value.name,
            engine=engine,
            agent_id=agent_id,
            workdir=workdir,
        )
        stored = await self.store.create_installation(installation, _token_hash(token), token[:8])
        return stored, token

    async def authenticate_installation(self, token: str | None) -> AgentInstallation:
        if not token:
            raise TeamError("INSTALLATION_AUTH_REQUIRED", "缺少接入凭据", 401)
        installation = await self.store.installation_by_token(_token_hash(token))
        if installation is None:
            raise TeamError("INSTALLATION_AUTH_INVALID", "接入凭据无效", 401)
        if not installation.enabled or installation.connection_state == "disconnected":
            raise TeamError("INSTALLATION_DISABLED", "接入实例已断开或停用", 403)
        return installation

    async def issue_probe(self, owner: str, installation_id: str) -> dict[str, Any]:
        installation = await self.store.installation(owner, installation_id)
        if not installation.enabled or installation.connection_state == "disconnected":
            raise TeamError("INSTALLATION_DISABLED", "接入实例已断开或停用", 403)
        nonce = secrets.token_urlsafe(24)
        expires_at = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        await self.store.save_probe(owner, installation_id, nonce, expires_at)
        return {
            "installation_id": installation.id,
            "nonce": nonce,
            "expires_at": expires_at,
        }

    async def complete_probe(
        self, installation: AgentInstallation, value: InstallationProbe
    ) -> AgentInstallation:
        if not await self.store.consume_probe(installation.id, value.nonce, utc_now()):
            raise TeamError("PROBE_INVALID", "连通性检查已过期或不匹配，请重新获取检查码", 422)
        capabilities = value.capabilities
        if len(json.dumps(capabilities, ensure_ascii=False)) > 131072:
            raise TeamError("CAPABILITY_LIMIT", "能力报告超过大小上限", 422)
        now = utc_now()
        updated = installation.model_copy(
            update={
                "connection_state": "connected",
                "engine_version": value.engine_version or installation.engine_version,
                "capabilities": capabilities,
                "connectivity": {
                    "verified": True,
                    "checked_at": now,
                    "engine_version": value.engine_version,
                },
                "config_state": value.config_state,
                "active_run_ids": value.active_run_ids,
                "last_seen_at": now,
            }
        )
        return await self.store.update_installation(
            updated,
            expected_revision=installation.revision,
            event_kind="installation_connected",
        )

    async def set_installation_enabled(
        self, owner: str, installation_id: str, enabled: bool
    ) -> AgentInstallation:
        installation = await self.store.installation(owner, installation_id)
        updated = installation.model_copy(
            update={
                "enabled": enabled,
                "connection_state": "connected"
                if enabled and installation.connection_state == "connected"
                else "registered"
                if enabled
                else "disconnected",
                "active_run_ids": [] if not enabled else installation.active_run_ids,
            }
        )
        saved = await self.store.update_installation(
            updated,
            expected_revision=installation.revision,
            event_kind="installation_disconnected" if not enabled else "installation_enabled",
        )
        if enabled:
            await self._catch_up_installation(owner, installation_id)
        return saved

    async def delete_installation(self, owner: str, installation_id: str) -> AgentInstallation:
        return await self.store.delete_installation(owner, installation_id)

    async def _catch_up_installation(self, owner: str, installation_id: str) -> None:
        bindings = await self.store.bindings(owner, installation_id=installation_id)
        all_jobs = await self.store.delivery_jobs(owner, installation_id=installation_id)
        for binding in bindings:
            if binding.sync_status in {"revoked", "cleaned"}:
                continue
            authorized, _, _ = await self._authorization(owner, binding.agent_id, binding.skill_id)
            if not authorized:
                continue
            state = await self.store.skill_state(owner, binding.skill_id)
            if not state.current_release_id:
                continue
            try:
                release = await self.store.release(owner, state.current_release_id)
            except TeamError:
                continue
            existing = [job for job in all_jobs if job.binding_id == binding.id]
            updated_binding, new_jobs, superseded = self._plan_binding(release, binding, existing)
            for job_id in superseded:
                job = next((item for item in existing if item.id == job_id), None)
                if job is not None:
                    await self.store.save_delivery_job(
                        job.model_copy(update={"status": "superseded", "updated_at": utc_now()})
                    )
            for job in new_jobs:
                saved_job = await self.store.save_delivery_job(job)
                all_jobs.append(saved_job)
            if _changed(binding, updated_binding):
                await self.store.save_binding(updated_binding)

    # ------------------------------------------------------------ 授权检查

    async def _authorization(
        self, owner: str, agent_id: str, skill_id: str
    ) -> tuple[bool, Any, Any]:
        try:
            skill = await self.team_store.asset(owner, "skill", skill_id)
            agent = await self.team_store.asset(owner, "agent", agent_id)
        except TeamError:
            return False, None, None
        allowed = bool(skill.enabled and agent.enabled and skill_id in agent.data.get("skills", []))
        return allowed, skill, agent

    async def reconcile_authorization(self, owner: str) -> list[SkillBinding]:
        revoked: list[SkillBinding] = []
        bindings = await self.store.bindings(owner)
        for binding in bindings:
            if binding.sync_status in {"revoked", "cleaned"}:
                continue
            try:
                installation = await self.store.installation(owner, binding.installation_id)
            except TeamError:
                installation = None
            if installation is not None and (
                not installation.enabled or installation.connection_state == "disconnected"
            ):
                continue
            authorized, _, _ = await self._authorization(owner, binding.agent_id, binding.skill_id)
            if authorized and installation is not None:
                continue
            updated = binding.model_copy(
                update={
                    "sync_status": "revoked",
                    "error": "授权已撤销、Skill/Agent 已停用或接入实例不可用",
                    "updated_at": utc_now(),
                }
            )
            saved = await self.store.save_binding(updated)
            jobs = await self.store.delivery_jobs(owner, binding_id=binding.id)
            for job in jobs:
                if job.status in {"pending", "downloaded", "failed", "conflict"}:
                    await self.store.save_delivery_job(
                        job.model_copy(
                            update={
                                "status": "cancelled",
                                "error": "授权已撤销",
                                "updated_at": utc_now(),
                            }
                        )
                    )
            revoked.append(saved)
        return revoked

    # ------------------------------------------------------------ 运行与 trace

    async def create_run(
        self, installation: AgentInstallation, value: RunRegistration
    ) -> ExternalRun:
        owner = installation.owner
        agent = await self.team_store.asset(owner, "agent", installation.agent_id)
        if not agent.enabled:
            raise TeamError("AGENT_DISABLED", "接入实例绑定的 Agent 已停用", 403)
        if value.task_id:
            job = await self.team_store.job(owner, value.task_id)
            if job.agent_id != installation.agent_id:
                raise TeamError("TASK_SCOPE", "任务不属于当前接入实例绑定的 Agent", 422)
        if value.resumed_from_run_id:
            previous = await self.store.run(owner, value.resumed_from_run_id)
            if previous.installation_id != installation.id:
                raise TeamError("RUN_SCOPE", "不能关联其他接入实例的运行", 422)
        run_id = value.run_id or identifier("run")
        if len(run_id) > 128 or not run_id.isascii() or not run_id.isprintable():
            raise TeamError("RUN_ID_INVALID", "运行 ID 必须是 1–128 个可打印 ASCII 字符", 422)
        approved: list[dict[str, Any]] = []
        bindings = await self.store.bindings(owner, installation_id=installation.id)
        for binding in bindings:
            if binding.sync_status in {"revoked", "cleaned"}:
                continue
            authorized, skill, _ = await self._authorization(
                owner, installation.agent_id, binding.skill_id
            )
            if not authorized or skill is None:
                continue
            approved.append(
                {
                    "skill_id": binding.skill_id,
                    "name": skill.data.get("name"),
                    "binding_id": binding.id,
                    "update_policy": binding.update_policy,
                    "target_release_id": binding.target_release_id,
                    "target_version": binding.target_version,
                    "installed_release_id": binding.installed_release_id,
                    "installed_version": binding.installed_version,
                }
            )
        run = ExternalRun(
            id=run_id,
            owner=owner,
            agent_id=installation.agent_id,
            installation_id=installation.id,
            task_id=value.task_id,
            origin="external",
            goal=value.goal,
            engine_session_id=value.engine_session_id,
            engine_turn_id=value.engine_turn_id,
            resumed_from_run_id=value.resumed_from_run_id,
            approved_skills=approved,
            local_manifest=value.local_manifest,
        )
        stored, created = await self.store.create_run(run)
        if created:
            await self.store.emit_event(
                owner,
                "run_registered",
                stored.id,
                {"installation_id": installation.id, "agent_id": stored.agent_id},
            )
        return stored

    async def append_events(
        self, installation: AgentInstallation, run_id: str, batch: EventBatch
    ) -> dict[str, Any]:
        run = await self.store.run(installation.owner, run_id)
        if run.installation_id != installation.id or run.origin != "external":
            raise TeamError("RUN_SCOPE", "当前接入实例不能提交该运行的事件", 403)
        events = [RunTraceEvent.model_validate(event.model_dump()) for event in batch.events]
        result = await self.store.append_trace_events(installation.owner, run_id, events)
        if result["accepted_event_ids"] or result["finalized"]:
            self.wake()
        return result

    async def record_receipt(
        self, installation: AgentInstallation, run_id: str, receipt: RunReceipt
    ) -> tuple[ExternalRun, bool]:
        run = await self.store.run(installation.owner, run_id)
        if run.installation_id != installation.id or run.origin != "external":
            raise TeamError("RUN_SCOPE", "当前接入实例不能提交该运行的回执", 403)
        result, finalized = await self.store.record_receipt(installation.owner, run_id, receipt)
        if finalized:
            self.wake()
        return result, finalized

    async def add_feedback(
        self, owner: str, run_id: str, value: FeedbackSubmission
    ) -> TaskFeedback:
        run = await self.store.run(owner, run_id)
        feedback = TaskFeedback(
            owner=owner,
            run_id=run.id,
            verdict=value.verdict,
            comment=self.redactor.text(value.comment),
            category=value.category,
            alternative=self.redactor.text(value.alternative) if value.alternative else None,
            skill_id=value.skill_id,
            actor=owner,
        )
        stored = await self.store.append_feedback(owner, run_id, feedback)
        self.wake()
        return stored

    # ------------------------------------------------------------ 绑定与分发

    async def create_binding(
        self, owner: str, installation_id: str, value: BindingCreate
    ) -> SkillBinding:
        installation = await self.store.installation(owner, installation_id)
        authorized, skill, _ = await self._authorization(
            owner, installation.agent_id, value.skill_id
        )
        if not authorized or skill is None:
            raise TeamError(
                "AUTHORIZATION_REQUIRED",
                "该 Skill 未获当前 Agent 授权或已停用，请先在 Agent 配置中授权",
                403,
            )
        state = await self.store.skill_state(owner, value.skill_id)
        if not state.current_release_id:
            await self.sync_skill_releases(owner)
            state = await self.store.skill_state(owner, value.skill_id)
        if not state.current_release_id:
            raise TeamError("RELEASE_MISSING", "Skill 尚无可用发布版本", 409)
        current = await self.store.release(owner, state.current_release_id)
        if value.update_policy == "follow" and value.target_release_id:
            if value.target_release_id != current.id:
                raise TeamError("BINDING_POLICY", "跟随更新策略不能固定旧版本", 422)
        if value.update_policy == "fixed" and value.target_release_id:
            target = await self.store.release(owner, value.target_release_id)
            if target.skill_id != value.skill_id:
                raise TeamError("RELEASE_SCOPE", "目标版本不属于这个 Skill", 422)
        else:
            target = current
        existing = await self.store.binding_by_key(owner, installation_id, value.skill_id)
        if existing is not None and existing.sync_status not in {"revoked", "cleaned"}:
            raise TeamError("BINDING_EXISTS", "该实例已绑定这个 Skill", 409)
        binding = SkillBinding(
            id=existing.id if existing is not None else identifier("binding"),
            owner=owner,
            agent_id=installation.agent_id,
            installation_id=installation_id,
            skill_id=value.skill_id,
            update_policy=value.update_policy,
            target_release_id=target.id,
            target_version=target.version,
            sync_status="pending",
            error=None,
            available_release_id=None,
            available_version=None,
            revision=existing.revision if existing is not None else 1,
            created_at=existing.created_at if existing is not None else utc_now(),
        )
        jobs: list[DeliveryJob] = []
        if value.update_policy == "follow":
            binding, jobs, _ = self._plan_binding(current, binding, [])
        else:
            jobs.append(self._new_delivery_job(binding, target, "deliver"))
            if current.version > target.version:
                binding = binding.model_copy(
                    update={
                        "available_release_id": current.id,
                        "available_version": current.version,
                    }
                )
                jobs.append(self._new_delivery_job(binding, current, "notify"))
        saved = await self.store.save_binding(binding)
        for job in jobs:
            await self.store.save_delivery_job(job)
        return saved

    async def update_binding(
        self, owner: str, binding_id: str, value: BindingUpdate
    ) -> SkillBinding:
        binding = await self.store.binding(owner, binding_id)
        if binding.revision != value.revision:
            raise TeamError("STALE_CONFIG", "安装关系已变化，请刷新后重试", 409)
        if binding.sync_status in {"revoked", "cleaned"}:
            raise TeamError("BINDING_REVOKED", "安装关系已撤销，不能直接修改", 409)
        authorized, _, _ = await self._authorization(owner, binding.agent_id, binding.skill_id)
        if not authorized:
            raise TeamError("AUTHORIZATION_REQUIRED", "Skill 授权已撤销", 403)
        state = await self.store.skill_state(owner, binding.skill_id)
        if not state.current_release_id:
            raise TeamError("RELEASE_MISSING", "Skill 尚无可用发布版本", 409)
        current = await self.store.release(owner, state.current_release_id)
        existing_jobs = await self.store.delivery_jobs(owner, binding_id=binding.id)
        updated = binding.model_copy(update={"update_policy": value.update_policy})
        new_jobs: list[DeliveryJob] = []
        superseded: list[str] = []
        if value.update_policy == "follow":
            if value.target_release_id and value.target_release_id != current.id:
                raise TeamError("BINDING_POLICY", "跟随更新策略不能固定旧版本", 422)
            updated = updated.model_copy(
                update={
                    "target_release_id": current.id,
                    "target_version": current.version,
                    "available_release_id": None,
                    "available_version": None,
                    "error": None,
                }
            )
            updated, new_jobs, superseded = self._plan_binding(current, updated, existing_jobs)
        else:
            target_id = value.target_release_id or binding.target_release_id or current.id
            target = await self.store.release(owner, target_id)
            if target.skill_id != binding.skill_id:
                raise TeamError("RELEASE_SCOPE", "目标版本不属于这个 Skill", 422)
            updated = updated.model_copy(
                update={
                    "target_release_id": target.id,
                    "target_version": target.version,
                    "sync_status": "installed"
                    if binding.installed_release_id == target.id
                    else "pending",
                    "error": None,
                    "available_release_id": current.id
                    if current.version > target.version
                    else None,
                    "available_version": current.version
                    if current.version > target.version
                    else None,
                }
            )
            for job in existing_jobs:
                if (
                    job.status in {"pending", "downloaded"}
                    and job.release_id != target.id
                    and job.id not in superseded
                ):
                    superseded.append(job.id)
            if binding.installed_release_id != target.id and not any(
                job.action == "deliver"
                and job.release_id == target.id
                and job.status not in {"superseded", "cancelled"}
                for job in existing_jobs
            ):
                new_jobs.append(self._new_delivery_job(updated, target, "deliver"))
            if current.version > target.version and not any(
                job.action == "notify"
                and job.release_id == current.id
                and job.status not in {"superseded", "cancelled"}
                for job in existing_jobs
            ):
                new_jobs.append(self._new_delivery_job(updated, current, "notify"))
        for job_id in superseded:
            found = next((item for item in existing_jobs if item.id == job_id), None)
            if found is not None:
                await self.store.save_delivery_job(
                    found.model_copy(update={"status": "superseded", "updated_at": utc_now()})
                )
        saved = await self.store.save_binding(updated)
        for job in new_jobs:
            await self.store.save_delivery_job(job)
        return saved

    async def remove_binding(self, owner: str, binding_id: str) -> SkillBinding:
        binding = await self.store.binding(owner, binding_id)
        if binding.sync_status == "revoked":
            return binding
        updated = binding.model_copy(
            update={
                "sync_status": "revoked",
                "error": "安装关系已移除",
                "updated_at": utc_now(),
            }
        )
        saved = await self.store.save_binding(updated)
        for job in await self.store.delivery_jobs(owner, binding_id=binding_id):
            if job.status in {"pending", "downloaded", "failed", "conflict"}:
                await self.store.save_delivery_job(
                    job.model_copy(update={"status": "cancelled", "updated_at": utc_now()})
                )
        return saved

    def _new_delivery_job(
        self, binding: SkillBinding, release: SkillRelease, action: str
    ) -> DeliveryJob:
        now = utc_now()
        status = "pending" if action == "deliver" else "notified"
        return DeliveryJob(
            owner=binding.owner,
            binding_id=binding.id,
            installation_id=binding.installation_id,
            skill_id=binding.skill_id,
            release_id=release.id,
            release_version=release.version,
            action=action,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            package_hash=release.package_hash if action == "deliver" else None,
            notified_at=now if action == "notify" else None,
        )

    def _plan_binding(
        self,
        release: SkillRelease,
        binding: SkillBinding,
        existing_jobs: list[DeliveryJob],
    ) -> tuple[SkillBinding, list[DeliveryJob], list[str]]:
        """按更新策略生成绑定目标与分发任务，返回待保存变更与需作废旧任务。"""
        new_jobs: list[DeliveryJob] = []
        superseded: list[str] = []
        updated = binding
        active_jobs = [
            job for job in existing_jobs if job.status not in {"superseded", "cancelled"}
        ]
        if binding.update_policy == "follow":
            updated = binding.model_copy(
                update={
                    "target_release_id": release.id,
                    "target_version": release.version,
                    "error": None,
                    "available_release_id": None,
                    "available_version": None,
                }
            )
            if binding.installed_release_id == release.id:
                updated = updated.model_copy(update={"sync_status": "installed"})
            else:
                updated = updated.model_copy(update={"sync_status": "pending"})
                if not any(
                    job.action == "deliver" and job.release_id == release.id for job in active_jobs
                ):
                    new_jobs.append(self._new_delivery_job(updated, release, "deliver"))
                for job in active_jobs:
                    if (
                        job.release_version < release.version
                        and job.status in {"pending", "downloaded", "failed", "conflict"}
                        and job.id not in superseded
                    ):
                        superseded.append(job.id)
            return updated, new_jobs, superseded
        # fixed：保留固定目标，只通知可用更新；初始/改定目标时仍需要首次安装任务
        if release.version > (binding.target_version or 0):
            updated = updated.model_copy(
                update={
                    "available_release_id": release.id,
                    "available_version": release.version,
                }
            )
            if not any(
                job.action == "notify" and job.release_id == release.id for job in active_jobs
            ):
                new_jobs.append(self._new_delivery_job(updated, release, "notify"))
        if (
            release.id == binding.target_release_id
            and binding.installed_release_id != release.id
            and not any(
                job.action == "deliver" and job.release_id == release.id for job in active_jobs
            )
        ):
            new_jobs.append(self._new_delivery_job(updated, release, "deliver"))
            updated = updated.model_copy(update={"sync_status": "pending"})
        return updated, new_jobs, superseded

    async def _plan_distribution(
        self, owner: str, release: SkillRelease, state: SkillState
    ) -> tuple[list[SkillBinding], list[DeliveryJob], list[str]]:
        if state.paused:
            return [], [], []
        bindings = await self.store.bindings(owner, skill_id=release.skill_id)
        all_jobs = await self.store.delivery_jobs(owner, limit=1000)
        updated_bindings: list[SkillBinding] = []
        new_jobs: list[DeliveryJob] = []
        superseded: list[str] = []
        for binding in bindings:
            if binding.sync_status in {"revoked", "cleaned"}:
                continue
            try:
                installation = await self.store.installation(owner, binding.installation_id)
            except TeamError:
                continue
            if not installation.enabled or installation.connection_state == "disconnected":
                continue
            authorized, _, _ = await self._authorization(owner, binding.agent_id, binding.skill_id)
            if not authorized:
                continue
            existing = [job for job in all_jobs if job.binding_id == binding.id]
            updated, jobs, old_jobs = self._plan_binding(release, binding, existing)
            if _changed(binding, updated):
                updated_bindings.append(updated)
            new_jobs.extend(jobs)
            superseded.extend(old_jobs)
        return updated_bindings, new_jobs, sorted(set(superseded))

    async def sync(
        self, installation: AgentInstallation, active_run_ids: list[str] | None = None
    ) -> dict[str, Any]:
        updated = installation.model_copy(
            update={
                "connection_state": "connected",
                "last_seen_at": utc_now(),
                "active_run_ids": active_run_ids
                if active_run_ids is not None
                else installation.active_run_ids,
            }
        )
        installation = await self.store.update_installation(
            updated, expected_revision=installation.revision, emit=False
        )
        await self.reconcile_authorization(installation.owner)
        bindings = await self.store.bindings(installation.owner, installation_id=installation.id)
        jobs = await self.store.delivery_jobs(
            installation.owner, installation_id=installation.id, limit=1000
        )
        revocations: list[dict[str, Any]] = []
        deliveries: list[dict[str, Any]] = []
        notifications: list[dict[str, Any]] = []
        for binding in bindings:
            if binding.sync_status == "revoked":
                try:
                    skill = await self.team_store.asset(
                        installation.owner, "skill", binding.skill_id
                    )
                    skill_name = skill.data.get("name")
                except TeamError:
                    skill_name = None
                revocations.append(
                    {
                        "binding_id": binding.id,
                        "skill_id": binding.skill_id,
                        "skill_name": skill_name,
                    }
                )
                continue
            if binding.sync_status == "cleaned":
                continue
            if binding.target_release_id:
                candidates = [
                    job
                    for job in jobs
                    if job.binding_id == binding.id
                    and job.action == "deliver"
                    and job.release_id == binding.target_release_id
                    and job.status in {"pending", "downloaded"}
                ]
                if candidates:
                    job = sorted(candidates, key=lambda item: item.created_at)[-1]
                    try:
                        release = await self.store.release(installation.owner, job.release_id)
                    except TeamError:
                        continue
                    deliveries.append(
                        {
                            "job_id": job.id,
                            "binding_id": binding.id,
                            "action": job.action,
                            "skill_id": job.skill_id,
                            "skill_name": release.name,
                            "release_id": job.release_id,
                            "version": job.release_version,
                            "package_hash": release.package_hash,
                            "update_policy": binding.update_policy,
                            "status": job.status,
                        }
                    )
            for job in jobs:
                if (
                    job.binding_id == binding.id
                    and job.action == "notify"
                    and job.status == "notified"
                ):
                    try:
                        release = await self.store.release(installation.owner, job.release_id)
                    except TeamError:
                        continue
                    notifications.append(
                        {
                            "job_id": job.id,
                            "binding_id": binding.id,
                            "skill_id": job.skill_id,
                            "skill_name": release.name,
                            "release_id": job.release_id,
                            "version": job.release_version,
                        }
                    )
        return {
            "installation_id": installation.id,
            "server_time": utc_now(),
            "deliveries": deliveries,
            "revocations": revocations,
            "notifications": notifications,
        }

    async def download_package(
        self, installation: AgentInstallation, job_id: str
    ) -> dict[str, Any]:
        job = await self.store.delivery_job(installation.owner, job_id)
        if job.installation_id != installation.id:
            raise TeamError("DELIVERY_SCOPE", "分发任务不属于当前接入实例", 403)
        if job.action != "deliver" or job.status in {"superseded", "cancelled"}:
            raise TeamError("DELIVERY_UNAVAILABLE", "该分发任务不可下载", 409)
        binding = await self.store.binding(installation.owner, job.binding_id)
        if binding.sync_status in {"revoked", "cleaned"}:
            raise TeamError("BINDING_REVOKED", "授权已撤销，不能下载 Skill", 403)
        authorized, _, _ = await self._authorization(
            installation.owner, binding.agent_id, binding.skill_id
        )
        if not authorized:
            await self.reconcile_authorization(installation.owner)
            raise TeamError("AUTHORIZATION_REQUIRED", "Skill 授权已撤销，不能下载", 403)
        if binding.target_release_id != job.release_id:
            await self.store.save_delivery_job(
                job.model_copy(update={"status": "superseded", "updated_at": utc_now()})
            )
            raise TeamError("DELIVERY_SUPERSEDED", "存在更新的目标版本，旧分发任务已作废", 409)
        release = await self.store.release(installation.owner, job.release_id)
        package = package_for_download(release, self.settings)
        package["skill_name"] = release.name
        package["update_policy"] = binding.update_policy
        return package

    async def ack_delivery(
        self, installation: AgentInstallation, job_id: str, value: DeliveryAck
    ) -> dict[str, Any]:
        owner = installation.owner
        job = await self.store.delivery_job(owner, job_id)
        if job.installation_id != installation.id:
            raise TeamError("DELIVERY_SCOPE", "分发任务不属于当前接入实例", 403)
        if value.release_id and value.release_id != job.release_id:
            raise TeamError("DELIVERY_RELEASE_MISMATCH", "回执的发布版本与分发任务不一致", 422)
        binding = await self.store.binding(owner, job.binding_id)
        release = await self.store.release(owner, job.release_id)
        if job.status in {"superseded", "cancelled"}:
            return {"status": "superseded", "job": job, "binding": binding}
        if binding.sync_status in {"revoked", "cleaned"}:
            if value.stage in {"failed", "conflict"}:
                return {"status": binding.sync_status, "job": job, "binding": binding}
            raise TeamError("BINDING_REVOKED", "安装关系已撤销，不能确认安装", 409)
        if value.stage == "downloaded":
            if job.action != "deliver":
                raise TeamError("DELIVERY_ACTION", "通知任务不需要下载回执", 422)
            if value.package_hash and value.package_hash != release.package_hash:
                raise TeamError("PACKAGE_HASH_MISMATCH", "下载包哈希不匹配", 422)
            if binding.target_release_id != job.release_id:
                job = await self.store.save_delivery_job(
                    job.model_copy(
                        update={
                            "status": "superseded",
                            "error": "存在更新的目标版本",
                            "updated_at": utc_now(),
                        }
                    )
                )
                return {"status": "superseded", "job": job, "binding": binding}
            job = await self.store.save_delivery_job(
                job.model_copy(
                    update={
                        "status": "downloaded",
                        "package_hash": release.package_hash,
                        "downloaded_at": utc_now(),
                        "attempts": min(1000, job.attempts + 1),
                        "error": None,
                    }
                )
            )
            binding = await self.store.save_binding(
                binding.model_copy(
                    update={
                        "sync_status": "downloaded",
                        "receipt_at": utc_now(),
                        "error": None,
                    }
                )
            )
            return {"status": "downloaded", "job": job, "binding": binding}
        if value.stage == "installed":
            if job.action != "deliver":
                raise TeamError("DELIVERY_ACTION", "通知任务不能确认安装", 422)
            if value.package_hash and value.package_hash != release.package_hash:
                raise TeamError("PACKAGE_HASH_MISMATCH", "安装包哈希不匹配", 422)
            if binding.target_release_id != job.release_id:
                job = await self.store.save_delivery_job(
                    job.model_copy(
                        update={
                            "status": "superseded",
                            "error": "延迟到达的旧安装回执不能覆盖新目标",
                            "updated_at": utc_now(),
                        }
                    )
                )
                return {"status": "superseded", "job": job, "binding": binding}
            if job.status == "installed" and binding.installed_release_id == job.release_id:
                return {"status": "installed", "job": job, "binding": binding}
            job = await self.store.save_delivery_job(
                job.model_copy(
                    update={
                        "status": "installed",
                        "package_hash": release.package_hash,
                        "installed_at": utc_now(),
                        "attempts": min(1000, job.attempts + 1),
                        "error": None,
                    }
                )
            )
            binding = await self.store.save_binding(
                binding.model_copy(
                    update={
                        "installed_release_id": release.id,
                        "installed_version": release.version,
                        "sync_status": "installed",
                        "receipt_at": utc_now(),
                        "error": None,
                    }
                )
            )
            return {"status": "installed", "job": job, "binding": binding}
        if value.stage in {"failed", "conflict"}:
            job = await self.store.save_delivery_job(
                job.model_copy(
                    update={
                        "status": value.stage,
                        "error": self.redactor.text(value.error or value.stage)[:4000],
                        "attempts": min(1000, job.attempts + 1),
                    }
                )
            )
            binding = await self.store.save_binding(
                binding.model_copy(
                    update={
                        "sync_status": value.stage,
                        "receipt_at": utc_now(),
                        "error": self.redactor.text(value.error or value.stage)[:4000],
                    }
                )
            )
            return {"status": value.stage, "job": job, "binding": binding}
        raise TeamError("DELIVERY_ACK_INVALID", "不支持的分发回执阶段", 422)

    async def ack_revocation(
        self, installation: AgentInstallation, binding_id: str
    ) -> SkillBinding:
        binding = await self.store.binding(installation.owner, binding_id)
        if binding.installation_id != installation.id:
            raise TeamError("BINDING_SCOPE", "安装关系不属于当前接入实例", 403)
        if binding.sync_status == "cleaned":
            return binding
        if binding.sync_status != "revoked":
            raise TeamError("BINDING_NOT_REVOKED", "安装关系未处于撤销状态", 409)
        return await self.store.save_binding(
            binding.model_copy(
                update={
                    "sync_status": "cleaned",
                    "receipt_at": utc_now(),
                    "error": binding.error or "已清理受管文件",
                }
            )
        )

    async def retry_delivery(self, owner: str, job_id: str) -> DeliveryJob:
        job = await self.store.delivery_job(owner, job_id)
        if job.status in {"pending", "downloaded", "installed", "notified"}:
            return job
        if job.status in {"superseded", "cancelled"}:
            raise TeamError("DELIVERY_SUPERSEDED", "已作废的分发任务不能重试", 409)
        binding = await self.store.binding(owner, job.binding_id)
        if binding.sync_status in {"revoked", "cleaned"}:
            raise TeamError("BINDING_REVOKED", "授权已撤销，不能重试分发", 409)
        authorized, _, _ = await self._authorization(owner, binding.agent_id, binding.skill_id)
        if not authorized:
            raise TeamError("AUTHORIZATION_REQUIRED", "Skill 授权已撤销，不能重试分发", 403)
        if binding.target_release_id != job.release_id:
            return await self.store.save_delivery_job(
                job.model_copy(update={"status": "superseded", "updated_at": utc_now()})
            )
        if job.action == "notify":
            job = await self.store.save_delivery_job(
                job.model_copy(
                    update={"status": "notified", "notified_at": utc_now(), "error": None}
                )
            )
            return job
        job = await self.store.save_delivery_job(
            job.model_copy(update={"status": "pending", "error": None})
        )
        await self.store.save_binding(
            binding.model_copy(update={"sync_status": "pending", "error": None})
        )
        return job

    async def import_skill(
        self, installation: AgentInstallation, value: SkillImport
    ) -> dict[str, Any]:
        owner = installation.owner
        try:
            files = decode_package_files(
                value.files,
                max_file_bytes=self.settings.skills.max_file_bytes,
                max_total_bytes=self.settings.learning.max_package_bytes,
                max_files=128,
            )
        except SkillError as exc:
            raise TeamError("SKILL_PACKAGE_INVALID", str(exc), 422) from exc
        if not any(path == "SKILL.md" for path, _ in files):
            raise TeamError("SKILL_INVALID", "导入包必须包含 SKILL.md", 422)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            staging = root / "staging"
            for relative, data in files:
                path = staging / validate_relative_path(relative)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            try:
                header = read_frontmatter(
                    staging / "SKILL.md", self.settings.skills.max_metadata_bytes
                )
                metadata = parse_metadata(header, "staging", strict_names=False)
            except SkillError as exc:
                raise TeamError("SKILL_INVALID", str(exc), 422) from exc
            target = root / metadata.name
            staging.rename(target)
            existing = [
                asset
                for asset in await self.team_store.assets(owner, "skill")
                if asset.data.get("name") == metadata.name
            ]
            if existing:
                skill_md = next(data for path, data in files if path == "SKILL.md")
                if existing[0].data.get("content_hash") == hashlib.sha256(skill_md).hexdigest():
                    state = await self.store.skill_state(owner, existing[0].id)
                    release = (
                        await self.store.release(owner, state.current_release_id)
                        if state.current_release_id
                        else None
                    )
                    return {
                        "skill": existing[0].model_dump(exclude={"owner"}),
                        "release": release.model_dump(mode="json") if release else None,
                    }
                raise TeamError("SKILL_EXISTS", "已有同名但内容不同的 Skill", 409)
            try:
                asset = await self.assets.register_skill(owner, str(target))
            except (SkillError, OSError) as exc:
                raise TeamError("SKILL_INVALID", str(exc), 422) from exc
        await self.sync_skill_releases(owner)
        state = await self.store.skill_state(owner, asset.id)
        release = (
            await self.store.release(owner, state.current_release_id)
            if state.current_release_id
            else None
        )
        return {
            "skill": asset.model_dump(exclude={"owner"}),
            "release": release.model_dump(mode="json") if release else None,
        }

    # ------------------------------------------------------------ 发布与恢复

    async def sync_skill_releases(self, owner: str) -> list[SkillRelease]:
        await self.reconcile_authorization(owner)
        created: list[SkillRelease] = []
        for asset in await self.team_store.assets(owner, "skill"):
            if not asset.enabled:
                continue
            directory = Path(str(asset.data.get("directory", "")))
            if not await asyncio.to_thread(directory.is_dir):
                continue
            state = await self.store.skill_state(owner, asset.id)
            current: SkillRelease | None = None
            if state.current_release_id:
                try:
                    current = await self.store.release(owner, state.current_release_id)
                except TeamError:
                    current = None
            if (
                current is not None
                and current.content_hash == asset.data.get("content_hash")
                and sorted(current.resources) == sorted(asset.data.get("resources", []))
            ):
                continue
            try:
                files = files_from_directory(directory, self.settings)
                origin = "initial" if current is None else "manual"
                reason = "导入当前 Skill 版本" if current is None else "管理页更新 Skill 内容"
                release, _, _ = await self._commit_new_release(
                    owner,
                    asset.id,
                    state,
                    files=files,
                    content=None,
                    origin=origin,
                    reason=reason,
                    base_release_id=current.id if current else None,
                    candidate=None,
                    source_run_ids=[],
                    publication_policy="manual",
                    event_kind="skill_released",
                    event_data={"origin": origin},
                )
                created.append(release)
            except (SkillError, OSError, TeamError) as exc:
                log.warning("同步 Skill 发布版本失败：%s", exc)
        return created

    async def _commit_new_release(
        self,
        owner: str,
        skill_id: str,
        state: SkillState,
        *,
        files: list[tuple[str, bytes]],
        content: str | None,
        origin: str,
        reason: str,
        base_release_id: str | None,
        candidate: SkillCandidate | None,
        source_run_ids: list[str],
        publication_policy: str,
        restored_from_release_id: str | None = None,
        event_kind: str = "skill_released",
        event_data: dict[str, Any] | None = None,
        expected_current_release_id: str | None = None,
    ) -> tuple[SkillRelease, SkillState, SkillCandidate | None]:
        if content is not None:
            files = [
                (path, content.encode("utf-8") if path == "SKILL.md" else data)
                for path, data in files
            ]
        package = build_package(
            owner, files, root=self.root, settings=self.settings, source=state.skill_id
        )
        try:
            version = await self.store.next_release_version(owner, skill_id)
            release = SkillRelease(
                owner=owner,
                skill_id=skill_id,
                version=version,
                name=package["name"],
                description=package["description"],
                package_dir=package["directory"],
                package_hash=package["package_hash"],
                content_hash=package["content_hash"],
                content=package["content"],
                resources=package["resources"],
                files=package["files"],
                parent_release_id=state.current_release_id,
                base_release_id=base_release_id,
                candidate_id=candidate.id if candidate else None,
                restored_from_release_id=restored_from_release_id,
                origin=origin,  # type: ignore[arg-type]
                reason=reason,
                source_run_ids=source_run_ids,
                publication_policy=publication_policy,
            )
            bindings, new_jobs, superseded = await self._plan_distribution(owner, release, state)
            candidate_to_save = candidate
            if candidate is not None:
                candidate_to_save = candidate.model_copy(
                    update={
                        "status": "published",
                        "published_release_id": release.id,
                        "publication_decision": {
                            **candidate.publication_decision,
                            "release_id": release.id,
                            "release_version": release.version,
                            "published_at": utc_now(),
                        },
                    }
                )
            release, new_state, saved_candidate = await self.store.commit_release(
                release,
                state,
                expected_current_release_id=(
                    expected_current_release_id
                    if expected_current_release_id is not None
                    else state.current_release_id
                ),
                bindings=bindings,
                new_jobs=new_jobs,
                superseded_job_ids=superseded,
                candidate=candidate_to_save,
                event_kind=event_kind,
                event_data=event_data or {"origin": origin},
            )
            self.wake()
            return release, new_state, saved_candidate
        except BaseException:
            shutil.rmtree(Path(package["directory"]).parent, ignore_errors=True)
            raise

    def _candidate_decision(
        self, candidate: SkillCandidate, state: SkillState, validation: CandidateValidation
    ) -> tuple[str, dict[str, Any]]:
        fatal = (
            not validation.format_ok
            or not validation.sources_ok
            or not validation.problem_cases
            or any(not case.passed for case in validation.problem_cases)
            or any(not case.passed for case in validation.typical_cases)
        )
        if fatal:
            return "validation_failed", {
                "reason": "validation_failed",
                "errors": validation.errors,
                "validated": False,
                "auto_eligible": False,
            }
        reasons: list[str] = []
        if validation.baseline_missing:
            reasons.append("baseline_missing")
        if validation.dependency_change:
            reasons.append("dependency_change")
        if validation.permission_change:
            reasons.append("permission_change")
        if state.paused:
            reasons.append("skill_paused")
        if state.publication_policy == "review":
            reasons.append("review_policy")
        if reasons:
            auto_eligible = (
                state.publication_policy == "auto_validated"
                and not validation.baseline_missing
                and not validation.dependency_change
                and not validation.permission_change
                and not state.paused
            )
            return "awaiting_review", {
                "reason": reasons[0],
                "reasons": reasons,
                "validated": True,
                "auto_eligible": auto_eligible,
                "errors": validation.errors,
            }
        return "awaiting_review", {
            "reason": "auto_ready",
            "validated": True,
            "auto_eligible": True,
            "errors": validation.errors,
        }

    async def _validate_candidate(
        self,
        owner: str,
        skill_id: str,
        skill_name: str,
        candidate: SkillCandidate,
        base_release: SkillRelease,
        runs: list[dict[str, Any]],
        feedback: list[dict[str, Any]],
    ) -> CandidateValidation:
        validation = self.validator.validate(
            owner=owner,
            skill_id=skill_id,
            skill_name=skill_name,
            base_release=base_release,
            proposed_content=candidate.proposed_content,
            runs=runs,
            feedback=feedback,
            source_run_ids=candidate.source_run_ids,
            source_feedback_ids=candidate.source_feedback_ids,
            source_event_ids=candidate.source_event_ids,
        )
        await self._record_internal_run(
            owner,
            "validation",
            f"验证 Skill 候选 {candidate.id}",
            "completed" if validation.passed else "failed",
            [
                {
                    "skill_id": skill_id,
                    "name": base_release.name,
                    "release_id": base_release.id,
                    "version": base_release.version,
                    "package_hash": base_release.package_hash,
                    "loaded": True,
                    "evidence": "validation",
                }
            ],
            "候选验证通过"
            if validation.passed
            else "候选验证未通过：" + "; ".join(validation.errors),
        )
        return validation

    async def _validate_and_save_candidate(
        self,
        owner: str,
        candidate: SkillCandidate,
        base_release: SkillRelease,
        state: SkillState,
        runs: list[dict[str, Any]],
        feedback: list[dict[str, Any]],
    ) -> SkillCandidate:
        validation = await self._validate_candidate(
            owner, candidate.skill_id, base_release.name, candidate, base_release, runs, feedback
        )
        candidate = candidate.model_copy(update={"validation": validation})
        status, decision = self._candidate_decision(candidate, state, validation)
        candidate = candidate.model_copy(
            update={"status": status, "publication_decision": decision}
        )
        saved = await self.store.save_candidate(candidate)
        if (
            saved.status == "awaiting_review"
            and decision.get("auto_eligible")
            and state.publication_policy == "auto_validated"
            and not state.paused
        ):
            saved = await self.attempt_publish_candidate(
                owner, saved.id, manual=False, user_verified=False
            )
        return saved

    async def attempt_publish_candidate(
        self,
        owner: str,
        candidate_id: str,
        *,
        manual: bool,
        user_verified: bool = False,
    ) -> SkillCandidate:
        candidate = await self.store.candidate(owner, candidate_id)
        if candidate.status == "published":
            return candidate
        if candidate.status == "rejected":
            raise TeamError("CANDIDATE_REJECTED", "候选已被拒绝，不能发布", 409)
        state = await self.store.skill_state(owner, candidate.skill_id)
        current = (
            await self.store.release(owner, state.current_release_id)
            if state.current_release_id
            else None
        )
        if current is None or candidate.base_release_id != current.id:
            updated = candidate.model_copy(
                update={
                    "status": "needs_remerge",
                    "publication_decision": {
                        "reason": "base_changed",
                        "current_release_id": state.current_release_id,
                        "auto_published": False,
                    },
                }
            )
            saved = await self.store.save_candidate(updated)
            await self.store.emit_event(
                owner,
                "candidate_changed",
                saved.id,
                {"status": saved.status, "reason": "base_changed"},
            )
            return saved
        validation = candidate.validation
        fatal = (
            not validation.format_ok
            or not validation.sources_ok
            or not validation.problem_cases
            or any(not case.passed for case in validation.problem_cases)
            or any(not case.passed for case in validation.typical_cases)
        )
        if fatal:
            if manual:
                raise TeamError("VALIDATION_FAILED", "候选未通过验证，不能发布", 409)
            updated = candidate.model_copy(
                update={
                    "status": "validation_failed",
                    "publication_decision": {
                        "reason": "validation_failed",
                        "errors": validation.errors,
                        "auto_published": False,
                    },
                }
            )
            return await self.store.save_candidate(updated)
        if state.paused:
            updated = candidate.model_copy(
                update={
                    "status": "awaiting_review",
                    "publication_decision": {
                        "reason": "skill_paused",
                        "validated": True,
                        "auto_eligible": False,
                        "auto_published": False,
                    },
                }
            )
            saved = await self.store.save_candidate(updated)
            if manual:
                raise TeamError("SKILL_PAUSED", "Skill 已暂停发布与分发，请先恢复", 409)
            return saved
        if manual:
            if (
                validation.baseline_missing
                or validation.dependency_change
                or validation.permission_change
            ) and not user_verified:
                raise TeamError(
                    "USER_VERIFICATION_REQUIRED",
                    "该候选缺少行为基线、存在依赖或权限变化，需要用户明确核验后发布",
                    409,
                )
        else:
            if (
                state.publication_policy != "auto_validated"
                or not validation.passed
                or validation.baseline_missing
                or validation.dependency_change
                or validation.permission_change
            ):
                return candidate
        base_release = await self.store.release(owner, candidate.base_release_id)
        files = release_files(base_release, self.settings)
        decision = {
            **candidate.publication_decision,
            "auto_published": not manual,
            "manual_publish": manual,
            "user_verified": user_verified,
        }
        candidate_for_release = candidate.model_copy(update={"publication_decision": decision})
        try:
            _, _, saved_candidate = await self._commit_new_release(
                owner,
                candidate.skill_id,
                state,
                files=files,
                content=candidate.proposed_content,
                origin="candidate",
                reason=candidate.reason,
                base_release_id=candidate.base_release_id,
                candidate=candidate_for_release,
                source_run_ids=candidate.source_run_ids,
                publication_policy="manual" if manual else "auto_validated",
                event_kind="skill_released",
                event_data={
                    "candidate_id": candidate.id,
                    "auto_published": not manual,
                    "manual_publish": manual,
                },
                expected_current_release_id=state.current_release_id,
            )
            assert saved_candidate is not None
            return saved_candidate
        except TeamError as exc:
            if exc.code != "STALE_RELEASE":
                raise
            updated = candidate.model_copy(
                update={
                    "status": "needs_remerge",
                    "publication_decision": {
                        "reason": "base_changed",
                        "current_release_id": state.current_release_id,
                        "auto_published": False,
                    },
                }
            )
            return await self.store.save_candidate(updated)

    async def verify_candidate(self, owner: str, candidate_id: str) -> SkillCandidate:
        candidate = await self.store.candidate(owner, candidate_id)
        if candidate.status in {"published", "rejected"}:
            return candidate
        state = await self.store.skill_state(owner, candidate.skill_id)
        current = (
            await self.store.release(owner, state.current_release_id)
            if state.current_release_id
            else None
        )
        if current is None or candidate.base_release_id != current.id:
            updated = candidate.model_copy(
                update={
                    "status": "needs_remerge",
                    "publication_decision": {
                        "reason": "base_changed",
                        "current_release_id": state.current_release_id,
                        "auto_published": False,
                    },
                }
            )
            return await self.store.save_candidate(updated)
        runs, feedback = await self._validation_inputs(
            owner, candidate.skill_id, candidate.source_run_ids
        )
        return await self._validate_and_save_candidate(
            owner, candidate, current, state, runs, feedback
        )

    async def remerge_candidate(self, owner: str, candidate_id: str) -> SkillCandidate:
        candidate = await self.store.candidate(owner, candidate_id)
        if candidate.status in {"published", "rejected"}:
            return candidate
        state = await self.store.skill_state(owner, candidate.skill_id)
        current = (
            await self.store.release(owner, state.current_release_id)
            if state.current_release_id
            else None
        )
        if current is None:
            raise TeamError("RELEASE_MISSING", "Skill 尚无可用发布版本", 409)
        if candidate.base_release_id == current.id:
            return candidate
        if not candidate.edit:
            updated = candidate.model_copy(
                update={
                    "status": "needs_remerge",
                    "publication_decision": {
                        "reason": "cannot_auto_remerge",
                        "current_release_id": current.id,
                        "auto_published": False,
                    },
                }
            )
            return await self.store.save_candidate(updated)
        try:
            proposed = apply_edit(current.content, candidate.edit)
        except ValueError as exc:
            updated = candidate.model_copy(
                update={
                    "status": "needs_remerge",
                    "publication_decision": {
                        "reason": "cannot_auto_remerge",
                        "error": str(exc),
                        "current_release_id": current.id,
                    },
                }
            )
            return await self.store.save_candidate(updated)
        runs, feedback = await self._validation_inputs(
            owner, candidate.skill_id, candidate.source_run_ids
        )
        updated = candidate.model_copy(
            update={
                "base_release_id": current.id,
                "base_version": current.version,
                "base_content_hash": current.content_hash,
                "proposed_content": proposed,
                "proposed_content_hash": _content_hash(proposed),
                "diff": unified_diff(current.content, proposed, current.name),
                "status": "draft",
                "merge_notes": [
                    *candidate.merge_notes,
                    f"基于版本 {current.version} 重新合并",
                ],
            }
        )
        return await self._validate_and_save_candidate(
            owner, updated, current, state, runs, feedback
        )

    async def reject_candidate(self, owner: str, candidate_id: str, reason: str) -> SkillCandidate:
        candidate = await self.store.candidate(owner, candidate_id)
        if candidate.status == "published":
            raise TeamError("CANDIDATE_PUBLISHED", "已发布候选不能拒绝", 409)
        updated = candidate.model_copy(
            update={
                "status": "rejected",
                "publication_decision": {
                    "reason": "rejected",
                    "comment": reason[:4000],
                    "rejected_at": utc_now(),
                },
            }
        )
        return await self.store.save_candidate(updated)

    async def rollback_release(
        self, owner: str, skill_id: str, value: RollbackRequest
    ) -> SkillRelease:
        await self.team_store.asset(owner, "skill", skill_id)
        state = await self.store.skill_state(owner, skill_id)
        target = await self.store.release(owner, value.release_id)
        if target.skill_id != skill_id:
            raise TeamError("RELEASE_SCOPE", "目标版本不属于这个 Skill", 422)
        if state.current_release_id == target.id:
            raise TeamError("RELEASE_CURRENT", "目标版本已经是当前正式版", 409)
        files = release_files(target, self.settings)
        release, _, _ = await self._commit_new_release(
            owner,
            skill_id,
            state,
            files=files,
            content=None,
            origin="rollback",
            reason=value.reason,
            base_release_id=target.id,
            candidate=None,
            source_run_ids=target.source_run_ids,
            publication_policy="manual",
            restored_from_release_id=target.id,
            event_kind="skill_rolled_back",
            event_data={"restored_from_release_id": target.id, "reason": value.reason},
            expected_current_release_id=state.current_release_id,
        )
        return release

    async def update_skill_policy(
        self, owner: str, skill_id: str, value: SkillPolicyUpdate
    ) -> SkillState:
        await self.team_store.asset(owner, "skill", skill_id)
        state = await self.store.skill_state(owner, skill_id)
        if value.revision is not None and value.revision != state.revision:
            raise TeamError("STALE_CONFIG", "Skill 发布状态已变化，请刷新后重试", 409)
        was_paused = state.paused
        updated = state.model_copy(
            update={
                "publication_policy": value.publication_policy
                if value.publication_policy is not None
                else state.publication_policy,
                "paused": value.paused if value.paused is not None else state.paused,
            }
        )
        saved = await self.store.save_skill_state(updated)
        if was_paused and not saved.paused and saved.current_release_id:
            current = await self.store.release(owner, saved.current_release_id)
            bindings, new_jobs, superseded = await self._plan_distribution(owner, current, saved)
            await self._save_planned(owner, bindings, new_jobs, superseded)
        return saved

    async def _save_planned(
        self,
        owner: str,
        bindings: list[SkillBinding],
        new_jobs: list[DeliveryJob],
        superseded: list[str],
    ) -> None:
        for job_id in superseded:
            try:
                job = await self.store.delivery_job(owner, job_id)
            except TeamError:
                continue
            await self.store.save_delivery_job(
                job.model_copy(update={"status": "superseded", "updated_at": utc_now()})
            )
        for job in new_jobs:
            await self.store.save_delivery_job(job)
        for binding in bindings:
            await self.store.save_binding(binding)

    # ------------------------------------------------------------ 学习触发与作业

    async def _run_detail(
        self,
        owner: str,
        run: ExternalRun,
        *,
        max_events: int | None = None,
        max_sequence: int | None = None,
        feedback_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        limit = max_events or self.settings.learning.max_events_per_trace
        events = await self.store.events(owner, run.id, limit=limit)
        if max_sequence is not None:
            events = [event for event in events if event.sequence <= max_sequence]
        feedback = await self.store.feedbacks(owner, run.id)
        if feedback_ids is not None:
            feedback = [item for item in feedback if item.id in feedback_ids]
        return {
            **run.model_dump(mode="json"),
            "events": [event.model_dump(mode="json") for event in events],
            "feedback": [item.model_dump(mode="json") for item in feedback],
        }

    async def _validation_inputs(
        self, owner: str, skill_id: str, source_run_ids: list[str]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        all_runs = await self.store.runs(owner, limit=200)
        selected: list[ExternalRun] = []
        source_set = set(source_run_ids)
        for run in all_runs:
            if run.origin in EXCLUDED_RUN_ORIGINS:
                continue
            uses_skill = any(
                isinstance(item, dict) and item.get("skill_id") == skill_id
                for item in [*run.used_skills, *run.approved_skills]
            )
            if run.id in source_set or uses_skill:
                selected.append(run)
            if len(selected) >= 30:
                break
        runs: list[dict[str, Any]] = []
        feedback: list[dict[str, Any]] = []
        for run in selected:
            detail = await self._run_detail(owner, run)
            runs.append(detail)
            feedback.extend(detail["feedback"])
        return runs, feedback

    async def _screen_event(self, event: OutboxEvent) -> bool:
        try:
            run = await self.store.run(event.owner, event.run_id)
        except TeamError:
            await self.store.archive_outbox([event.cursor])
            return False
        if run.origin in EXCLUDED_RUN_ORIGINS:
            await self.store.archive_outbox([event.cursor])
            return False
        used = [
            entry
            for entry in run.used_skills
            if isinstance(entry, dict)
            and entry.get("skill_id")
            and entry.get("release_id")
            and entry.get("loaded") is True
        ]
        if not used:
            await self.store.archive_outbox([event.cursor])
            return False
        signals: list[dict[str, Any]] = []
        if event.kind == "feedback":
            feedback_id = str(event.payload.get("feedback_id") or "")
            if not feedback_id:
                await self.store.archive_outbox([event.cursor])
                return False
            feedback = await self.store.feedback(event.owner, feedback_id)
            if feedback.verdict == "accepted":
                await self.store.archive_outbox([event.cursor])
                return False
            if feedback.verdict == "rejected" and feedback.category == "preference":
                await self.store.archive_outbox([event.cursor])
                return False
            targets = [
                entry
                for entry in used
                if not feedback.skill_id or entry.get("skill_id") == feedback.skill_id
            ]
            if not targets:
                await self.store.archive_outbox([event.cursor])
                return False
            for entry in targets:
                skill_id = str(entry["skill_id"])
                release_id = str(entry["release_id"])
                kind = (
                    "user_correction"
                    if feedback.verdict == "corrected" or feedback.category == "method"
                    else "user_feedback"
                )
                signals.append(
                    {
                        "owner": run.owner,
                        "source_key": f"{run.id}:{skill_id}:{kind}:{feedback.id}",
                        "skill_id": skill_id,
                        "release_id": release_id,
                        "run_id": run.id,
                        "kind": kind,
                        "signature": kind,
                        "payload": {
                            "feedback_id": feedback.id,
                            "verdict": feedback.verdict,
                            "category": feedback.category,
                            "has_alternative": bool(feedback.alternative),
                        },
                    }
                )
        elif event.kind == "run_terminal":
            events = await self.store.events(
                event.owner, run.id, limit=self.settings.learning.max_events_per_trace
            )
            if run.status == "failed":
                code = None
                tool = None
                for item in reversed(events):
                    if item.kind in {"tool_failed", "error"}:
                        payload = item.payload
                        code = (
                            payload.get("code")
                            or payload.get("error_code")
                            or (payload.get("error") or {}).get("code")
                            if isinstance(payload.get("error"), dict)
                            else payload.get("code") or payload.get("error_code")
                        )
                        tool = payload.get("tool_name") or payload.get("name")
                        if code or tool:
                            break
                signature = str(code or tool or (run.receipt.reason if run.receipt else "failed"))
                for entry in used:
                    skill_id = str(entry["skill_id"])
                    release_id = str(entry["release_id"])
                    signals.append(
                        {
                            "owner": run.owner,
                            "source_key": f"{run.id}:{skill_id}:repeated_failure:{signature}",
                            "skill_id": skill_id,
                            "release_id": release_id,
                            "run_id": run.id,
                            "kind": "repeated_failure",
                            "signature": signature,
                            "payload": {
                                "failure_code": code,
                                "tool": tool,
                                "complete": run.completeness == "complete",
                            },
                        }
                    )
            else:
                alternatives = [item for item in events if item.kind == "validated_alternative"]
                for item in alternatives:
                    summary = (
                        item.payload.get("summary")
                        or item.payload.get("method")
                        or item.payload.get("alternative")
                    )
                    for entry in used:
                        skill_id = str(entry["skill_id"])
                        release_id = str(entry["release_id"])
                        signals.append(
                            {
                                "owner": run.owner,
                                "source_key": f"{run.id}:{skill_id}:validated_alternative:"
                                f"{item.event_id}",
                                "skill_id": skill_id,
                                "release_id": release_id,
                                "run_id": run.id,
                                "kind": "validated_alternative",
                                "signature": "validated_alternative",
                                "payload": {
                                    "event_id": item.event_id,
                                    "summary": summary,
                                },
                            }
                        )
        if not signals:
            await self.store.archive_outbox([event.cursor])
            return False
        await self.store.record_signals(signals)
        groups: dict[tuple[str, str], set[str]] = {}
        for signal in signals:
            groups.setdefault((signal["skill_id"], signal["release_id"]), set()).add(
                signal["signature"]
            )
        committed = False
        for (skill_id, release_id), signatures in groups.items():
            unlinked_by_signature: dict[str, list[dict[str, Any]]] = {}
            eligible = False
            trigger_kind = ""
            for signature in signatures:
                rows = await self.store.unlinked_signals(
                    event.owner, skill_id, release_id, signature
                )
                unlinked_by_signature[signature] = rows
                if signature in {"user_correction", "user_feedback", "validated_alternative"}:
                    if rows:
                        eligible = True
                        trigger_kind = signature
                elif len(rows) >= self.settings.learning.repeat_failure_threshold:
                    eligible = True
                    trigger_kind = "repeated_failure"
            if not eligible:
                continue
            all_unlinked: list[dict[str, Any]] = []
            seen_cursors: set[int] = set()
            for rows in unlinked_by_signature.values():
                for row in rows:
                    if row["cursor"] not in seen_cursors:
                        seen_cursors.add(row["cursor"])
                        all_unlinked.append(row)
            if not all_unlinked:
                continue
            try:
                base_release = await self.store.release(event.owner, release_id)
            except TeamError:
                continue
            run_ids = sorted({row["run_id"] for row in all_unlinked})
            watermark_runs: list[dict[str, Any]] = []
            feedback_ids: set[str] = set()
            for run_id in run_ids:
                try:
                    related = await self.store.run(event.owner, run_id)
                except TeamError:
                    continue
                watermark_runs.append(
                    {
                        "run_id": run_id,
                        "last_sequence": related.max_sequence,
                        "feedback_ids": list(related.feedback_ids),
                        "completeness": related.completeness,
                    }
                )
                feedback_ids.update(related.feedback_ids)
            for row in all_unlinked:
                payload = row.get("payload") or {}
                if isinstance(payload, dict) and payload.get("feedback_id"):
                    feedback_ids.add(str(payload["feedback_id"]))
            watermark_signals = [
                {
                    "kind": row["kind"],
                    "signature": row["signature"],
                    "run_id": row["run_id"],
                    "payload": row.get("payload", {}),
                }
                for row in all_unlinked
            ]
            fingerprint = digest(
                {
                    "owner": event.owner,
                    "skill_id": skill_id,
                    "release_id": release_id,
                    "policy_version": self.settings.learning.policy_version,
                    "signals": sorted(row["cursor"] for row in all_unlinked),
                    "runs": watermark_runs,
                    "feedback_ids": sorted(feedback_ids),
                }
            )
            job = LearningJob(
                owner=event.owner,
                skill_id=skill_id,
                base_release_id=release_id,
                base_version=base_release.version,
                policy_version=self.settings.learning.policy_version,
                trigger_kind=trigger_kind,
                input_watermark={
                    "runs": watermark_runs,
                    "signals": watermark_signals,
                    "feedback_ids": sorted(feedback_ids),
                },
                input_fingerprint=fingerprint,
            )
            actual, created = await self.store.commit_learning_job(
                job,
                [row["cursor"] for row in all_unlinked],
                [event.cursor],
            )
            committed = True
            if created:
                self.wake()
        if not committed:
            await self.store.archive_outbox([event.cursor])
        return committed

    async def screen_outbox(self) -> int:
        pending = await self.store.outbox_pending(limit=100)
        count = 0
        for event in pending:
            try:
                await self._screen_event(event)
            except Exception:
                log.exception("学习筛选 outbox 事件失败")
            count += 1
        return count

    async def process_jobs(self) -> int:
        jobs = await self.store.pending_jobs(limit=10)
        count = 0
        for job in jobs:
            running = job.model_copy(update={"status": "running", "started_at": utc_now()})
            running = await self.store.save_job(running)
            try:
                async with asyncio.timeout(self.settings.learning.timeout_seconds):
                    await self._run_job(running)
            except Exception as exc:
                log.exception("集中学习任务失败")
                failed = running.model_copy(
                    update={
                        "status": "failed",
                        "outcome": "error",
                        "error": self.redactor.text(str(exc))[:4000],
                        "finished_at": utc_now(),
                    }
                )
                await self.store.save_job(failed)
                await self.store.emit_event(
                    running.owner,
                    "learning_job_failed",
                    running.id,
                    {"error": failed.error},
                )
            count += 1
        return count

    def _infer_edit(
        self, base_content: str, revised_content: str, edit: dict[str, Any]
    ) -> dict[str, Any]:
        if edit:
            return edit
        base = base_content.rstrip()
        if revised_content.startswith(base):
            appended = revised_content[len(base) :].strip()
            if appended:
                return {"kind": "append_text", "text": appended}
        return {}

    async def _run_job(self, job: LearningJob) -> None:
        owner = job.owner
        try:
            base_release = await self.store.release(owner, job.base_release_id)
        except TeamError:
            failed = job.model_copy(
                update={
                    "status": "failed",
                    "outcome": "error",
                    "error": "基础发布版本已不存在",
                    "finished_at": utc_now(),
                }
            )
            await self.store.save_job(failed)
            return
        watermark = job.input_watermark
        run_details: list[dict[str, Any]] = []
        feedback_all: list[dict[str, Any]] = []
        for entry in watermark.get("runs", []):
            if not isinstance(entry, dict) or not entry.get("run_id"):
                continue
            try:
                run = await self.store.run(owner, str(entry["run_id"]))
            except TeamError:
                continue
            detail = await self._run_detail(
                owner,
                run,
                max_sequence=int(entry.get("last_sequence") or run.max_sequence),
                feedback_ids=set(entry.get("feedback_ids", [])),
            )
            run_details.append(detail)
            feedback_all.extend(detail["feedback"])
        previous_candidate = await self.store.open_candidate(
            owner, job.skill_id, job.base_release_id
        )
        request = LearningRequest(
            owner=owner,
            skill_id=job.skill_id,
            skill_name=base_release.name,
            skill_description=base_release.description,
            base_release_id=base_release.id,
            base_version=base_release.version,
            base_content=base_release.content,
            base_files=base_release.files,
            policy_version=job.policy_version,
            trigger_kind=job.trigger_kind,
            signals=watermark.get("signals", []),
            runs=run_details,
            feedback=feedback_all,
            previous_candidate=previous_candidate.model_dump(mode="json")
            if previous_candidate
            else None,
        )
        decision = await self.engine.analyze(request)
        job = job.model_copy(
            update={
                "outcome": decision.outcome if decision.outcome != "candidate" else None,
                "diagnosis": decision.diagnosis,
                "reason": decision.reason,
                "usage": decision.usage,
                "engine": self.engine.name,
            }
        )
        if decision.outcome != "candidate":
            finished = job.model_copy(update={"status": "completed", "finished_at": utc_now()})
            await self.store.save_job(finished)
            await self.store.emit_event(
                owner,
                "learning_job_completed",
                finished.id,
                {"outcome": decision.outcome, "diagnosis": decision.diagnosis},
            )
            await self._record_internal_run(
                owner,
                "learning",
                f"学习任务 {job.id}（{job.trigger_kind}）",
                "completed",
                [
                    {
                        "skill_id": job.skill_id,
                        "name": base_release.name,
                        "release_id": base_release.id,
                        "version": base_release.version,
                        "package_hash": base_release.package_hash,
                        "loaded": True,
                        "evidence": "learning",
                    }
                ],
                f"{decision.outcome}: {decision.reason}",
            )
            return
        proposed_content = decision.revised_content
        if not proposed_content and decision.edit:
            try:
                proposed_content = apply_edit(base_release.content, decision.edit)
            except ValueError:
                proposed_content = None
        if not proposed_content:
            finished = job.model_copy(
                update={
                    "status": "completed",
                    "outcome": "insufficient_evidence",
                    "finished_at": utc_now(),
                    "reason": "学习引擎提出候选但没有可应用的修订内容",
                }
            )
            await self.store.save_job(finished)
            return
        edit = self._infer_edit(base_release.content, proposed_content, decision.edit)
        source_run_ids = decision.source_run_ids or [
            str(item.get("id")) for item in run_details if item.get("id")
        ]
        source_feedback_ids = decision.source_feedback_ids or [
            str(item.get("id")) for item in feedback_all if item.get("id")
        ]
        source_event_ids = decision.source_event_ids or [
            str(event.get("event_id"))
            for item in run_details
            for event in item.get("events", [])
            if isinstance(event, dict)
            and event.get("event_id")
            and event.get("kind")
            in {"tool_failed", "error", "validated_alternative", "tool_started"}
        ]
        proposed_hash = _content_hash(proposed_content)
        diff = unified_diff(base_release.content, proposed_content, base_release.name)
        validation_runs, validation_feedback = await self._validation_inputs(
            owner, job.skill_id, source_run_ids
        )
        existing = await self.store.open_candidate(owner, job.skill_id, job.base_release_id)
        if existing is not None:
            merged_runs = sorted({*existing.source_run_ids, *source_run_ids})
            merged_feedback = sorted({*existing.source_feedback_ids, *source_feedback_ids})
            merged_events = sorted({*existing.source_event_ids, *source_event_ids})
            merged_jobs = [*existing.job_ids, job.id]
            notes = list(existing.merge_notes)
            if existing.proposed_content_hash == proposed_hash:
                notes.append(f"学习任务 {job.id} 合并相同修订的证据")
                candidate = existing.model_copy(
                    update={
                        "source_run_ids": merged_runs,
                        "source_feedback_ids": merged_feedback,
                        "source_event_ids": merged_events,
                        "job_ids": merged_jobs,
                        "merge_notes": notes,
                    }
                )
                if existing.status in {"draft", "validation_failed", "needs_remerge"}:
                    state = await self.store.skill_state(owner, job.skill_id)
                    candidate = await self._validate_and_save_candidate(
                        owner,
                        candidate,
                        base_release,
                        state,
                        validation_runs,
                        validation_feedback,
                    )
                else:
                    candidate = await self.store.save_candidate(candidate)
            elif existing.status in {"draft", "validation_failed", "needs_remerge"}:
                notes.append(f"学习任务 {job.id} 更新了候选修订正文")
                candidate = existing.model_copy(
                    update={
                        "proposed_content": proposed_content,
                        "proposed_content_hash": proposed_hash,
                        "diff": diff,
                        "edit": edit,
                        "reason": decision.reason,
                        "applicability": decision.applicability,
                        "expected_benefit": decision.expected_benefit,
                        "validation_plan": decision.validation_plan,
                        "source_run_ids": merged_runs,
                        "source_feedback_ids": merged_feedback,
                        "source_event_ids": merged_events,
                        "job_ids": merged_jobs,
                        "merge_notes": notes,
                    }
                )
                state = await self.store.skill_state(owner, job.skill_id)
                candidate = await self._validate_and_save_candidate(
                    owner,
                    candidate,
                    base_release,
                    state,
                    validation_runs,
                    validation_feedback,
                )
            else:
                notes.append(
                    f"学习任务 {job.id} 提出不同修订（{proposed_hash[:12]}），已合并证据，"
                    "正文保留待审核版本"
                )
                candidate = await self.store.save_candidate(
                    existing.model_copy(
                        update={
                            "source_run_ids": merged_runs,
                            "source_feedback_ids": merged_feedback,
                            "source_event_ids": merged_events,
                            "job_ids": merged_jobs,
                            "merge_notes": notes,
                        }
                    )
                )
            finished = job.model_copy(
                update={
                    "status": "completed",
                    "outcome": "candidate_merged",
                    "candidate_id": candidate.id,
                    "finished_at": utc_now(),
                }
            )
            await self.store.save_job(finished)
            await self.store.emit_event(
                owner,
                "learning_job_completed",
                finished.id,
                {"outcome": "candidate_merged", "candidate_id": candidate.id},
            )
            await self._record_internal_run(
                owner,
                "learning",
                f"学习任务 {job.id}（{job.trigger_kind}）",
                "completed",
                [
                    {
                        "skill_id": job.skill_id,
                        "name": base_release.name,
                        "release_id": base_release.id,
                        "version": base_release.version,
                        "package_hash": base_release.package_hash,
                        "loaded": True,
                        "evidence": "learning",
                    }
                ],
                f"candidate_merged: {candidate.id}",
            )
            return
        candidate = SkillCandidate(
            owner=owner,
            skill_id=job.skill_id,
            base_release_id=base_release.id,
            base_version=base_release.version,
            base_content_hash=base_release.content_hash,
            status="draft",
            proposed_content=proposed_content,
            proposed_content_hash=proposed_hash,
            diff=diff,
            edit=edit,
            reason=decision.reason,
            applicability=decision.applicability,
            affected_resources=decision.affected_resources,
            expected_benefit=decision.expected_benefit,
            validation_plan=decision.validation_plan,
            source_run_ids=source_run_ids,
            source_feedback_ids=source_feedback_ids,
            source_event_ids=source_event_ids,
            job_ids=[job.id],
            category=decision.category,
        )
        state = await self.store.skill_state(owner, job.skill_id)
        candidate = await self._validate_and_save_candidate(
            owner,
            candidate,
            base_release,
            state,
            validation_runs,
            validation_feedback,
        )
        finished = job.model_copy(
            update={
                "status": "completed",
                "outcome": "candidate",
                "candidate_id": candidate.id,
                "finished_at": utc_now(),
            }
        )
        await self.store.save_job(finished)
        await self.store.emit_event(
            owner,
            "learning_job_completed",
            finished.id,
            {"outcome": "candidate", "candidate_id": candidate.id},
        )
        await self._record_internal_run(
            owner,
            "learning",
            f"学习任务 {job.id}（{job.trigger_kind}）",
            "completed",
            [
                {
                    "skill_id": job.skill_id,
                    "name": base_release.name,
                    "release_id": base_release.id,
                    "version": base_release.version,
                    "package_hash": base_release.package_hash,
                    "loaded": True,
                    "evidence": "learning",
                }
            ],
            f"candidate: {candidate.id}",
        )

    async def _record_internal_run(
        self,
        owner: str,
        origin: str,
        goal: str,
        status: str,
        used_skills: list[dict[str, Any]],
        summary: str,
    ) -> ExternalRun:
        now = utc_now()
        receipt_status = status if status in {"completed", "failed", "cancelled"} else "completed"
        run = ExternalRun(
            id=identifier("run"),
            owner=owner,
            agent_id="orbit-internal",
            installation_id="orbit-internal",
            origin=origin,  # type: ignore[arg-type]
            goal=goal[:16000],
            status=receipt_status,  # type: ignore[arg-type]
            receipt=RunReceipt(
                status=receipt_status,  # type: ignore[arg-type]
                last_sequence=1,
                occurred_at=now,
                summary=summary[:8000],
                used_skills=used_skills,
            ),
            sealed=True,
            completeness="complete",
            last_contiguous_sequence=1,
            max_sequence=1,
            used_skills=used_skills,
            finalized=True,
            finalized_at=now,
            sealed_at=now,
        )
        event = RunTraceEvent(
            schema_version=TRACE_SCHEMA_VERSION,
            event_id=identifier("event"),
            run_id=run.id,
            sequence=1,
            kind="run_terminal",
            occurred_at=now,
            payload={"status": receipt_status, "origin": origin, "summary": summary[:2000]},
        )
        async with self.store.ledger.transaction() as db:
            await self.store.record_terminal_run_tx(
                db, run, [event], {"complete": True, "status": receipt_status}
            )
        return run

    # ------------------------------------------------------------ 效果评估

    async def evaluation_summary(self, owner: str, skill_id: str) -> dict[str, Any]:
        """按版本统计未参与提炼的运行，对比业务成功率、纠正、错误复用和成本。"""
        await self.team_store.asset(owner, "skill", skill_id)
        releases = await self.store.releases(owner, skill_id)
        release_by_id = {item.id: item for item in releases}
        candidates = await self.store.candidates(owner, skill_id=skill_id)
        source_runs = {run_id for item in candidates for run_id in item.source_run_ids}
        jobs = [item for item in await self.store.jobs(owner) if item.skill_id == skill_id]
        runs = await self.store.runs(owner, limit=500)
        groups: dict[str, dict[str, Any]] = {}
        validation_runs: dict[str, int] = {}
        for run in runs:
            if run.origin in EXCLUDED_RUN_ORIGINS:
                if run.origin == "validation":
                    for candidate in candidates:
                        if candidate.id in run.goal:
                            validation_runs[candidate.base_release_id] = (
                                validation_runs.get(candidate.base_release_id, 0) + 1
                            )
                            break
                continue
            used = [
                entry
                for entry in run.used_skills
                if isinstance(entry, dict)
                and entry.get("skill_id") == skill_id
                and entry.get("loaded") is True
                and entry.get("release_id")
            ]
            if not used:
                continue
            feedback = await self.store.feedbacks(owner, run.id)
            events = await self.store.events(
                owner, run.id, limit=self.settings.learning.max_events_per_trace
            )
            failure = None
            if run.status == "failed":
                for event in reversed(events):
                    if event.kind in {"tool_failed", "error"}:
                        failure = (
                            event.payload.get("code")
                            or event.payload.get("error_code")
                            or event.payload.get("tool_name")
                            or "failed"
                        )
                        if failure:
                            break
                failure = str(failure or "failed")
            for entry in used:
                release_id = str(entry["release_id"])
                release = release_by_id.get(release_id)
                group = groups.setdefault(
                    release_id,
                    {
                        "release_id": release_id,
                        "version": release.version if release else entry.get("version"),
                        "evaluated_runs": 0,
                        "source_runs_excluded": 0,
                        "successes": 0,
                        "human_corrections": 0,
                        "failed_runs": 0,
                        "failure_signatures": {},
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "model_calls": 0,
                        "tool_calls": 0,
                    },
                )
                if run.id in source_runs:
                    group["source_runs_excluded"] += 1
                    continue
                group["evaluated_runs"] += 1
                corrections = sum(
                    1 for item in feedback if item.verdict in {"corrected", "rejected"}
                )
                group["human_corrections"] += corrections
                if run.status == "completed" and corrections == 0:
                    group["successes"] += 1
                if run.status == "failed":
                    group["failed_runs"] += 1
                    if failure:
                        group["failure_signatures"][failure] = (
                            group["failure_signatures"].get(failure, 0) + 1
                        )
                usage = run.receipt.usage if run.receipt else {}
                group["input_tokens"] += int(usage.get("input_tokens") or 0)
                group["output_tokens"] += int(usage.get("output_tokens") or 0)
                group["model_calls"] += int(usage.get("model_calls") or 0)
                group["tool_calls"] += int(usage.get("tool_calls") or 0)
        results: list[dict[str, Any]] = []
        for release_id, group in groups.items():
            evaluated = group["evaluated_runs"]
            failed = group["failed_runs"]
            repeated_failed = sum(
                count for count in group["failure_signatures"].values() if count >= 2
            )
            results.append(
                {
                    "release_id": release_id,
                    "version": group["version"],
                    "evaluated_runs": evaluated,
                    "source_runs_excluded": group["source_runs_excluded"],
                    "business_success_rate": round(group["successes"] / evaluated, 4)
                    if evaluated
                    else None,
                    "human_corrections": group["human_corrections"],
                    "error_reuse_rate": round(repeated_failed / failed, 4) if failed else 0.0,
                    "execution_cost": {
                        "input_tokens": group["input_tokens"],
                        "output_tokens": group["output_tokens"],
                        "model_calls": group["model_calls"],
                        "tool_calls": group["tool_calls"],
                    },
                    "learning_cost": {
                        "jobs": sum(1 for item in jobs if item.base_release_id == release_id),
                        "validation_runs": validation_runs.get(release_id, 0),
                        "total_skill_jobs": len(jobs),
                        "total_validation_runs": sum(validation_runs.values()),
                    },
                    "failure_signatures": group["failure_signatures"],
                }
            )
        results.sort(key=lambda item: item["version"] or 0)
        return {
            "skill_id": skill_id,
            "excluded_source_runs": len(source_runs),
            "releases": results,
            "note": "仅统计未参与提炼的运行；成本汇总执行、学习与验证的合计计数。",
        }

    # ------------------------------------------------------------ Orbit 自有运行

    async def record_orbit_terminal_tx(self, db: aiosqlite.Connection, job: TeamJob) -> None:
        status_map = {
            "completed": "completed",
            "failed": "failed",
            "cancelled": "cancelled",
        }
        status = status_map.get(job.status, "completed")
        loaded_names: set[str] = set()
        if job.session_id:
            cursor = await db.execute(
                "SELECT data FROM harness_sessions WHERE id=? AND owner=?",
                (job.session_id, job.owner),
            )
            row = await cursor.fetchone()
            if row is not None:
                try:
                    data = json.loads(row[0])
                    loaded = data.get("loaded_skills")
                    if isinstance(loaded, dict):
                        loaded_names = {str(key) for key in loaded}
                except (ValueError, TypeError):
                    loaded_names = set()
        approved: list[dict[str, Any]] = []
        used: list[dict[str, Any]] = []
        for entry in job.snapshot.get("skills", []):
            if not isinstance(entry, dict):
                continue
            data = entry.get("data") or {}
            skill_id = str(entry.get("id") or "")
            name = str(data.get("name") or "")
            content_hash = data.get("content_hash")
            if not skill_id:
                continue
            release = (
                await self.store.release_for_content_tx(db, job.owner, skill_id, str(content_hash))
                if content_hash
                else None
            )
            approved.append(
                {
                    "skill_id": skill_id,
                    "name": name,
                    "content_hash": content_hash,
                    "release_id": release.id if release else None,
                    "version": release.version if release else None,
                }
            )
            if name in loaded_names and release is not None:
                used.append(
                    {
                        "skill_id": skill_id,
                        "name": name,
                        "release_id": release.id,
                        "version": release.version,
                        "package_hash": release.package_hash,
                        "content_hash": release.content_hash,
                        "loaded": True,
                        "evidence": "orbit_session",
                        "verified": True,
                        "observed_at": utc_now(),
                    }
                )
        now = utc_now()
        receipt = RunReceipt(
            status=status,  # type: ignore[arg-type]
            last_sequence=1,
            occurred_at=now,
            summary=(job.output or "")[:8000] or None,
            reason=job.error,
            used_skills=used,
        )
        run = ExternalRun(
            id=identifier("run"),
            owner=job.owner,
            agent_id=job.agent_id,
            installation_id="orbit-employee",
            task_id=job.id,
            origin="orbit_employee",
            goal=job.text[:16000],
            engine_session_id=job.session_id,
            engine_turn_id=job.turn_id,
            status=status,  # type: ignore[arg-type]
            receipt=receipt,
            sealed=True,
            completeness="complete",
            last_contiguous_sequence=1,
            max_sequence=1,
            approved_skills=approved,
            used_skills=used,
            finalized=True,
            finalized_at=now,
            sealed_at=now,
            created_at=job.created_at,
            updated_at=now,
        )
        event = RunTraceEvent(
            schema_version=TRACE_SCHEMA_VERSION,
            event_id=identifier("event"),
            run_id=run.id,
            sequence=1,
            kind="run_terminal",
            occurred_at=now,
            payload={
                "status": status,
                "origin": "orbit_employee",
                "job_id": job.id,
                "output": (job.output or "")[:2000] or None,
                "error": job.error,
            },
        )
        await self.store.record_terminal_run_tx(
            db, run, [event], {"complete": True, "status": status}
        )
