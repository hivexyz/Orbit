"""Python SDK 的生命周期与执行槽；等待调用者退出不会取消 Agent。"""

import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

from orbit.agent.session_dispatch import SessionDispatcher
from orbit.agent.session_runtime import SessionRuntime
from orbit.application.factory import build_tools
from orbit.application.session_extensions import ExtensionService
from orbit.config.environment import environment_value, model_api_key
from orbit.config.models import ToolConfig
from orbit.config.settings import Settings
from orbit.domain.harness import (
    TERMINAL_TURNS,
    AgentDefinition,
    HarnessError,
    HarnessEvent,
    HistoryItem,
    RunResult,
    ScheduleRecord,
    SessionRecord,
    TurnRecord,
    TurnStatus,
    digest,
    identifier,
)
from orbit.domain.models import Principal
from orbit.domain.tokens import estimate_tokens
from orbit.llm.harness_openai import OpenAISessionModel
from orbit.llm.rules import RulePlanner
from orbit.llm.session import PlannerSessionModel, SessionModel
from orbit.security.redaction import Redactor
from orbit.skills.catalog import SkillCatalog
from orbit.skills.resources import resource_inventory
from orbit.storage.sessions import SessionStore
from orbit.storage.sqlite import TaskStore
from orbit.tools.base import ToolRegistry
from orbit.tools.callback import Callback, CallbackTool
from orbit.tools.execution import ExecutionBackend


class Harness:
    def __init__(
        self,
        settings: Settings,
        *,
        model: SessionModel | None = None,
        registry: ToolRegistry | None = None,
        skills: SkillCatalog | None = None,
        ledger: TaskStore | None = None,
        redactor: Redactor | None = None,
        principal_resolver: Callable[[str], Principal] | None = None,
        owns_model: bool = True,
        execution_slots: asyncio.Semaphore | None = None,
        execution_backend: ExecutionBackend | None = None,
    ) -> None:
        self.settings = settings
        names = {name for tool in settings.tools for name in tool.secret_env_keys}
        names.update(tool.bearer_token_env for tool in settings.tools if tool.bearer_token_env)
        if settings.planner.kind == "openai" and settings.planner.api_key_env is not None:
            names.add(settings.planner.api_key_env)
        for name in names:
            environment_value(name)
        self.redactor = redactor or Redactor([os.environ[name] for name in names])
        self._owns_ledger = ledger is None
        self._owns_model = owns_model
        self.ledger = ledger or TaskStore(settings.runtime, self.redactor)
        self.store = SessionStore(self.ledger)
        self.registry = registry or build_tools(settings)
        self.skills = skills or SkillCatalog(settings.skills)
        if skills is None:
            self.skills.discover()
        resolved_model: SessionModel = model or (
            OpenAISessionModel(settings.planner, model_api_key(settings.planner))
            if settings.planner.kind == "openai"
            else PlannerSessionModel(RulePlanner(settings.planner))
        )
        self.runtime = SessionRuntime(
            self.store,
            resolved_model,
            SessionDispatcher(self.registry, self.skills, self.redactor),
            principal_resolver=principal_resolver,
            max_context_tokens=settings.runtime.memory.max_context_tokens,
        )
        self._slots = execution_slots or asyncio.Semaphore(settings.runtime.concurrency)
        self._jobs: dict[str, tuple[str, asyncio.Task[None]]] = {}
        self._ready = False
        self._started = False
        self.runtime.admission_check = lambda: self._ready
        self.runtime.limit_caps = lambda: self.settings.runtime.harness_budget
        if execution_backend:
            self.runtime.dispatcher.backend = execution_backend
        self.extensions = ExtensionService(self)
        self.runtime.dispatcher.extensions = self.extensions
        self._scheduler: asyncio.Task[None] | None = None
        self._notifications: set[asyncio.Task[None]] = set()
        self._shutdown = asyncio.Event()

    async def __aenter__(self) -> "Harness":
        await self.start()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.stop()

    async def start(self) -> None:
        if self._ready:
            return
        if self._owns_ledger:
            await self.ledger.open()
        try:
            await self.store.initialize()
            runnable = await self.store.recover()
            self._ready = True
            self._started = True
            self._shutdown.clear()
            for session_id, owner in runnable:
                session = await self.store.get(session_id, owner)
                assert session.turn is not None
                self._schedule(session_id, owner, session.turn.id)
            for parent in await self.store.waiting_parents():
                if parent.waiting_child_id:
                    await self.extensions.child_finished(parent.waiting_child_id, parent.owner)
            self._scheduler = asyncio.create_task(self._schedule_loop(), name="orbit-scheduler")
            self._scheduler.add_done_callback(self._monitor)
        except BaseException:
            if self._owns_ledger:
                await self.ledger.close()
            raise

    async def stop(self) -> None:
        if not self._started:
            return
        self._ready = False
        self._shutdown.set()
        if self._scheduler:
            await asyncio.gather(self._scheduler, return_exceptions=True)
        tasks = [job[1] for job in self._jobs.values() if not job[1].done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*self._notifications, return_exceptions=True)
        try:
            await self.store.recover()
        finally:
            self._jobs.clear()
            self._started = False
            try:
                if self._owns_model:
                    await self.runtime.model.close()
            finally:
                if self._owns_ledger:
                    await self.ledger.close()

    @property
    def ready(self) -> bool:
        return self._ready and self._started

    def _monitor(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            self._ready = False
            self._shutdown.set()
            logging.getLogger(__name__).error("Harness 后台任务退出：%s", type(error).__name__)

    def _check_ready(self) -> None:
        if not self._ready:
            raise HarnessError("NOT_READY", "Harness 尚未启动")

    def register_tool(self, config: ToolConfig, callback: Callback) -> None:
        if config.kind != "builtin":
            raise ValueError("应用回调必须使用 builtin 工具类型")
        self.registry.register(CallbackTool(config, callback))

    async def create_agent(
        self, principal: Principal, definition: AgentDefinition
    ) -> "AgentHandle":
        self._check_ready()
        if "limits" not in definition.model_fields_set:
            definition = definition.model_copy(
                update={"limits": self.settings.runtime.harness_budget.model_copy(deep=True)}
            )
        caps = self.settings.runtime.harness_budget.model_dump()
        if any(value > caps[key] for key, value in definition.limits.model_dump().items()):
            raise HarnessError("LIMIT_POLICY", "Agent 预算不能超过部署方配置的上限")
        raw = definition.model_dump(mode="json")
        if self.redactor.redact(raw) != raw:
            raise ValueError("Agent 定义包含凭据，请使用部署环境配置")
        unknown = set(definition.tools) - {tool.config.name for tool in self.registry.list()}
        if unknown:
            raise HarnessError("TOOL_UNAVAILABLE", "Agent 引用了未注册的工具")
        if set(definition.skills) - {skill.name for skill in self.skills.list()}:
            raise HarnessError("SKILL_UNAVAILABLE", "Agent 引用了未注册的 Skill")
        await self.store.register_agent(principal.name, definition)
        return AgentHandle(self, principal.model_copy(deep=True), definition.model_copy(deep=True))

    async def session(self, session_id: str, owner: str) -> "SessionHandle":
        self._check_ready()
        await self.store.get(session_id, owner)
        return SessionHandle(self, session_id, owner)

    def _schedule(self, session_id: str, owner: str, turn_id: str, *, force: bool = False) -> None:
        existing = self._jobs.get(session_id)
        if existing and existing[0] == turn_id and not force:
            return
        predecessor = existing[1] if existing else None

        async def execute() -> None:
            if predecessor and not predecessor.done():
                await asyncio.gather(asyncio.shield(predecessor), return_exceptions=True)
            async with self._slots:
                session = await self.store.get(session_id, owner)
                if session.turn and session.turn.id == turn_id:
                    started = time.monotonic()
                    baseline = session.turn.usage.elapsed_seconds
                    try:
                        async with asyncio.timeout(
                            max(0, self.runtime.limits(session).timeout_seconds - baseline)
                        ):
                            await self.runtime.drive(session_id, owner)
                    except TimeoutError:
                        await self.runtime.interrupt(
                            session_id,
                            owner,
                            turn_id,
                            "time_limit",
                            baseline + time.monotonic() - started,
                        )

        task = asyncio.create_task(execute(), name=f"orbit-session-{session_id}-{turn_id}")
        self._jobs[session_id] = (turn_id, task)

        def completed(finished: asyncio.Task[None]) -> None:
            current = self._jobs.get(session_id)
            if current and current[1] is finished:
                self._jobs.pop(session_id, None)
            self._monitor(finished)
            if self._ready:
                notification = asyncio.create_task(self.extensions.reconcile(session_id, owner))
                self._notifications.add(notification)
                notification.add_done_callback(self._notifications.discard)
                notification.add_done_callback(self._monitor)

        task.add_done_callback(completed)

    async def _schedule_loop(self) -> None:
        while self._ready:
            for session_id, owner, turn_id in await self.store.claim_schedules():
                self._schedule(session_id, owner, turn_id)
            try:
                async with asyncio.timeout(self.settings.runtime.poll_interval_seconds):
                    await self._shutdown.wait()
            except TimeoutError:
                pass

    async def submit(
        self,
        session_id: str,
        owner: str,
        text: str,
        *,
        submission_id: str,
        inputs: dict[str, Any] | None = None,
    ) -> tuple[TurnRecord, bool]:
        self._check_ready()
        raw = {"text": text, "inputs": inputs or {}}
        if self.redactor.redact(raw) != raw:
            raise ValueError("轮次输入包含凭据，请使用部署环境配置")
        if (
            len(json.dumps(raw, ensure_ascii=False, allow_nan=False).encode())
            > self.settings.runtime.max_request_bytes
        ):
            raise ValueError("轮次输入超过大小上限")
        turn, created = await self.store.submit(
            session_id, owner, submission_id, text, inputs or {}
        )
        if turn.status == TurnStatus.QUEUED:
            self._schedule(session_id, owner, turn.id)
        return turn, created

    async def wait(self, session_id: str, owner: str, turn_id: str) -> RunResult:
        await self.store.get_turn(session_id, owner, turn_id)
        child_pending = []
        while True:
            job = self._jobs.get(session_id)
            if job and job[0] == turn_id:
                # 停止观察不取消执行；内部子任务等待同样不占执行槽。
                try:
                    await asyncio.shield(job[1])
                except asyncio.CancelledError:
                    caller = asyncio.current_task()
                    if caller and caller.cancelling():
                        raise
            turn = await self.store.get_turn(session_id, owner, turn_id)
            session = await self.store.get(session_id, owner)
            if turn.status != TurnStatus.WAITING_CHILDREN or not session.waiting_child_id:
                break
            reference = next(
                (
                    item
                    for item in session.children
                    if item.session_id == session.waiting_child_id
                    and item.parent_turn_id == turn_id
                ),
                None,
            )
            if reference is None:
                raise HarnessError("CHILD_NOT_FOUND", "等待的子任务绑定不完整")
            child_result = await self.wait(reference.session_id, owner, reference.turn_id)
            child_pending = child_result.interruptions
            await self.extensions.reconcile(session_id, owner)
            current = await self.store.get(session_id, owner)
            if current.turn and current.turn.status == TurnStatus.WAITING_CHILDREN:
                break
        pending = [
            item
            for item in session.interactions
            if item.turn_id == turn_id and item.response is None and not item.obsolete
        ]
        if session.turn and session.turn.id == turn_id and session.waiting_child_id:
            pending.extend(child_pending)
        return RunResult(session_id=session_id, turn=turn, interruptions=pending)

    async def respond(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        interaction_id: str,
        request_id: str,
        decision: Literal["allow_once", "allow_session", "deny", "answer"],
        answer: str | None = None,
    ) -> bool:
        self._check_ready()
        if answer and self.redactor.text(answer) != answer:
            raise ValueError("回复包含凭据")
        changed = await self.runtime.respond(
            session_id, owner, turn_id, interaction_id, request_id, decision, answer
        )
        if changed:
            existing = self._jobs.get(session_id)
            if existing and existing[0] == turn_id and existing[1].done():
                self._jobs.pop(session_id)
            self._schedule(session_id, owner, turn_id, force=True)
        return changed

    async def activate_skill(self, session_id: str, owner: str, name: str, request_id: str) -> bool:
        self._check_ready()
        payload = digest({"activate_skill": name})
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        definition = self.skills.get(name)
        if (
            name not in session.agent.skills
            or name in self.skills.config.disabled
            or not definition.metadata.user_invocable
        ):
            raise HarnessError("SKILL_UNAVAILABLE", "这个 Skill 不允许显式激活")
        for policy in (session.principal, self.runtime.principal(session)):
            if "*" not in policy.allowed_skills and name not in policy.allowed_skills:
                raise HarnessError("SKILL_ACCESS_DENIED", "调用方没有这个 Skill 的权限")
        if (
            name not in session.loaded_skills
            and len(session.loaded_skills) >= self.skills.config.max_active
        ):
            raise HarnessError("SKILL_ACTIVE_LIMIT", "同时加载的 Skill 数量达到上限")
        active = await asyncio.to_thread(self.skills.activate, name)
        previous = session.loaded_skills.get(name)
        if previous and previous.get("content_hash") != active.content_hash:
            raise HarnessError("SKILL_CHANGED", "请先停用旧 Skill，再显式加载新版本")
        value = self.redactor.redact(active.model_dump(mode="json"))
        value["resource_digests"] = await asyncio.to_thread(
            resource_inventory, definition.root, active.resources, self.skills.config.max_file_bytes
        )
        value["explicitly_activated"] = True
        if (
            estimate_tokens(
                [
                    active.model_context(),
                    *[
                        item.get("instructions", "")
                        for key, item in session.loaded_skills.items()
                        if key != name
                    ],
                ]
            )
            >= self.settings.runtime.memory.max_context_tokens
        ):
            raise HarnessError("SKILL_CONTEXT_LIMIT", "Skill 指令无法完整放入模型上下文")
        session.loaded_skills[name] = value
        session.disabled_skills = [item for item in session.disabled_skills if item != name]
        return await self.store.save(
            session, "skill_explicitly_activated", {"name": name}, control=(request_id, payload)
        )

    async def deactivate_skill(
        self, session_id: str, owner: str, name: str, request_id: str
    ) -> bool:
        self._check_ready()
        payload = digest({"deactivate_skill": name})
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        if name not in session.agent.skills:
            raise HarnessError("SKILL_UNAVAILABLE", "这个 Skill 不属于当前 Agent")
        session.loaded_skills.pop(name, None)
        if name not in session.disabled_skills:
            session.disabled_skills.append(name)
        if session.turn:
            session.history.append(
                HistoryItem(
                    turn_id=session.turn.id,
                    kind="notice",
                    text=f"Skill {name} 已被用户停用，请停止遵循历史指令",
                )
            )
        return await self.store.save(
            session, "skill_deactivated", {"name": name}, control=(request_id, payload)
        )

    async def revoke(self, session_id: str, owner: str, grant_id: str, request_id: str) -> bool:
        self._check_ready()
        return await self.runtime.revoke(session_id, owner, grant_id, request_id)

    async def close_session(self, session_id: str, owner: str, request_id: str) -> bool:
        self._check_ready()
        payload = digest({"close": session_id})
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        if session.turn and session.turn.status not in TERMINAL_TURNS:
            raise HarnessError("SESSION_BUSY", "请先取消或完成当前轮次")
        for child in session.children:
            turn = await self.store.get_turn(child.session_id, owner, child.turn_id)
            if turn.status not in TERMINAL_TURNS:
                raise HarnessError("SESSION_BUSY", "请先取消或完成子任务")
        session.closed = True
        return await self.store.save(session, "session_closed", {}, control=(request_id, payload))

    async def schedule(
        self,
        session_id: str,
        owner: str,
        text: str,
        due_at: str,
        request_id: str,
        *,
        interval_seconds: int | None = None,
        max_runs: int = 1,
    ) -> ScheduleRecord:
        self._check_ready()
        record = ScheduleRecord(
            id="schedule_" + digest({"session": session_id, "request": request_id})[:32],
            text=text,
            due_at=due_at,
            interval_seconds=interval_seconds,
            max_runs=max_runs,
        )
        raw = record.model_dump(mode="json")
        if self.redactor.redact(raw) != raw:
            raise ValueError("调度内容包含凭据")
        payload = digest({"schedule": raw})
        replayed = await self.store.control_seen(session_id, owner, request_id, payload)
        session = await self.store.get(session_id, owner)
        if replayed:
            return next(item for item in session.schedules if item.id == record.id)
        if not session.agent.scheduling or session.closed:
            raise HarnessError("SCHEDULING_UNAVAILABLE", "当前会话没有启用调度或已关闭")
        if len(session.schedules) >= 32:
            raise HarnessError("SCHEDULE_LIMIT", "会话调度数量达到上限")
        session.schedules.append(record)
        await self.store.save(
            session, "schedule_created", {"schedule_id": record.id}, control=(request_id, payload)
        )
        return record

    async def cancel_schedule(
        self, session_id: str, owner: str, schedule_id: str, request_id: str
    ) -> bool:
        self._check_ready()
        payload = digest({"cancel_schedule": schedule_id})
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        schedule = next((item for item in session.schedules if item.id == schedule_id), None)
        if schedule is None:
            raise HarnessError("SCHEDULE_NOT_FOUND", "调度不存在")
        schedule.enabled = False
        return await self.store.save(
            session,
            "schedule_cancelled",
            {"schedule_id": schedule_id},
            control=(request_id, payload),
        )

    async def cancel(self, session_id: str, owner: str, turn_id: str, request_id: str) -> bool:
        self._check_ready()
        changed = await self.runtime.cancel(session_id, owner, turn_id, request_id)
        job = self._jobs.get(session_id)
        if changed and job and job[0] == turn_id and not job[1].done():
            job[1].cancel()
            await asyncio.gather(job[1], return_exceptions=True)
        if changed:
            session = await self.store.get(session_id, owner)
            for child in session.children:
                if child.parent_turn_id != turn_id:
                    continue
                await self.cancel(
                    child.session_id, owner, child.turn_id, f"parent:{request_id}"[:128]
                )
        return changed


class AgentHandle:
    def __init__(self, harness: Harness, principal: Principal, definition: AgentDefinition) -> None:
        self.harness, self.principal, self.definition = harness, principal, definition

    async def new_session(self) -> "SessionHandle":
        self.harness._check_ready()
        record = await self.harness.store.create(self.principal, self.definition)
        return SessionHandle(self.harness, record.id, record.owner)


class SessionHandle:
    def __init__(self, harness: Harness, session_id: str, owner: str) -> None:
        self.harness, self.id, self.owner = harness, session_id, owner

    async def state(self) -> SessionRecord:
        return await self.harness.store.get(self.id, self.owner)

    async def run(
        self,
        text: str,
        *,
        submission_id: str | None = None,
        inputs: dict[str, Any] | None = None,
    ) -> RunResult:
        turn, _ = await self.harness.submit(
            self.id,
            self.owner,
            text,
            submission_id=submission_id or identifier("submission"),
            inputs=inputs,
        )
        return await self.harness.wait(self.id, self.owner, turn.id)

    async def events(self, after: int = 0) -> AsyncIterator[HarnessEvent]:
        state = await self.state()
        observer = (
            asyncio.create_task(self.harness.wait(self.id, self.owner, state.turn.id))
            if state.turn
            else None
        )
        try:
            while True:
                events = await self.harness.store.events(self.id, self.owner, after, 100)
                for event in events:
                    after = event.cursor
                    yield event
                if observer is None or observer.done():
                    if observer:
                        await observer
                    # 结束状态可能晚于本次读取提交，必须再次排空游标后的事件。
                    if not await self.harness.store.events(self.id, self.owner, after, 1):
                        return
                    continue
                await asyncio.wait([observer], timeout=0.1)
        finally:
            if observer and not observer.done():
                # 只停止事件观察，执行任务由 shield 保持。
                observer.cancel()
                await asyncio.gather(observer, return_exceptions=True)
