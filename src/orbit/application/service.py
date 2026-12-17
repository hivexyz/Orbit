"""任务服务拥有组件生命周期，API 与命令行共享同一执行逻辑。"""

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

from orbit.agent.context import ExecutionContext
from orbit.agent.engine import Agent
from orbit.application.factory import build_tools
from orbit.application.harness import Harness
from orbit.config.environment import environment_value, model_api_key
from orbit.config.settings import Settings
from orbit.domain.models import Error, Principal, TaskRecord, TaskRequest, TaskStatus
from orbit.llm.base import Planner
from orbit.llm.harness_openai import OpenAISessionModel
from orbit.llm.openai import OpenAIPlanner
from orbit.llm.rules import RulePlanner
from orbit.llm.session import PlannerSessionModel
from orbit.security.auth import Authenticator
from orbit.security.redaction import Redactor
from orbit.skills.catalog import SkillCatalog
from orbit.storage.sqlite import TaskStore, TraceLimitExceeded
from orbit.tools.base import ToolRegistry
from orbit.workflows.builtins import MetricBriefWorkflow, VersionBriefWorkflow
from orbit.workflows.registry import WorkflowRegistry

logger = logging.getLogger(__name__)


class TaskService:
    def __init__(
        self,
        settings: Settings,
        *,
        registry: ToolRegistry | None = None,
        workflows: WorkflowRegistry | None = None,
        skills: SkillCatalog | None = None,
    ) -> None:
        self.settings = settings
        self.auth = Authenticator(settings.auth)
        secret_names = {name for tool in settings.tools for name in tool.secret_env_keys}
        secret_names.update(
            tool.bearer_token_env for tool in settings.tools if tool.bearer_token_env
        )
        for name in secret_names:
            environment_value(name)
        secrets = self.auth.secrets + [os.environ[name] for name in secret_names]
        planner: Planner
        if settings.planner.kind == "openai":
            key = model_api_key(settings.planner)
            if key:
                secrets.append(key)
            planner = OpenAIPlanner(settings.planner, key)
        else:
            planner = RulePlanner(settings.planner)
        self.redactor = Redactor(secrets)
        self.registry = registry or build_tools(settings)
        workflow_registry = workflows or WorkflowRegistry()
        if workflows is None:
            workflow_registry.register(VersionBriefWorkflow())
            workflow_registry.register(MetricBriefWorkflow())
        skill_catalog = skills or SkillCatalog(settings.skills)
        if skills is None:
            skill_catalog.discover()
        self.agent = Agent(planner, workflow_registry, skills=skill_catalog)
        self.store = TaskStore(settings.runtime, self.redactor)
        self._execution_slots = asyncio.Semaphore(settings.runtime.concurrency)
        self.harness = Harness(
            settings,
            model=OpenAISessionModel(settings.planner, key)
            if settings.planner.kind == "openai"
            else PlannerSessionModel(planner),
            registry=self.registry,
            skills=skill_catalog,
            ledger=self.store,
            redactor=self.redactor,
            principal_resolver=self.auth.principal,
            owns_model=settings.planner.kind == "openai",
            execution_slots=self._execution_slots,
        )
        self._workers: list[asyncio.Task[None]] = []
        self._active: dict[str, asyncio.Task[None]] = {}
        self._contexts: dict[str, ExecutionContext] = {}
        self._wake = asyncio.Event()
        self._shutdown = asyncio.Event()
        self._maintenance: asyncio.Task[None] | None = None
        self._stopping = False
        self._started = False
        self._unhealthy = False

    @property
    def ready(self) -> bool:
        return self._started and not self._stopping and not self._unhealthy and self.harness.ready

    async def start(self) -> None:
        try:
            await self.store.open()
            recovered = await self.store.recover()
            await self.harness.start()
            if recovered:
                logger.warning("已标记 %s 个中断任务", recovered)
            self._workers = [
                asyncio.create_task(self._worker(), name=f"orbit-worker-{i}")
                for i in range(self.settings.runtime.concurrency)
            ]
            self._maintenance = asyncio.create_task(self._maintain(), name="orbit-maintenance")
            self._started = True
        except BaseException:
            await self.store.close()
            await self.agent.planner.close()
            raise

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        self._shutdown.set()
        try:
            await self.harness.stop()
        except Exception as exc:
            logger.error("会话运行时清理失败：%s", type(exc).__name__)
        if self._workers:
            _, pending = await asyncio.wait(
                self._workers, timeout=self.settings.runtime.shutdown_grace_seconds
            )
            for worker in pending:
                worker.cancel()
            await asyncio.gather(*self._workers, return_exceptions=True)
            await self.store.recover()
        if self._maintenance:
            await self._maintenance
        await self.agent.planner.close()
        await self.store.close()
        self._started = False

    async def submit(
        self,
        principal: Principal,
        request: TaskRequest,
        key: str | None = None,
    ) -> tuple[TaskRecord, bool]:
        if not self.ready:
            raise RuntimeError("任务服务尚未就绪")
        raw = request.model_dump(mode="json")
        # 凭据通过部署环境注入；拒绝把凭据任务明文写入持久化账本。
        if self.redactor.redact(raw) != raw:
            raise ValueError("任务输入包含凭据，请改用工具配置中的环境变量")
        serialized = json.dumps(raw, ensure_ascii=False, allow_nan=False).encode()
        if len(serialized) > self.settings.runtime.max_request_bytes:
            raise ValueError("任务输入超过大小上限")
        if key is not None and (
            not 1 <= len(key) <= 128 or not key.isascii() or not key.isprintable()
        ):
            raise ValueError("Idempotency-Key 必须是 1–128 个可打印 ASCII 字符")
        record, created = await self.store.create(principal.name, request, key)
        self._wake.set()
        return record, created

    async def cancel(self, task_id: str, owner: str) -> TaskRecord | None:
        context = self._contexts.get(task_id)
        report = (
            self.agent.finalizer.failure(
                context.memory,
                context.budget,
                Error(code="TASK_CANCELLED", message="任务已取消，已发生的外部操作需单独核对"),
                reason="cancelled",
            ).report
            if context
            else None
        )
        record = await self.store.cancel(task_id, owner, report)
        active = self._active.get(task_id)
        if record and record.status == TaskStatus.CANCELLED and active:
            active.cancel()
        return record

    async def _worker(self) -> None:
        try:
            while not self._stopping:
                record = await self.store.claim()
                if record is None:
                    self._wake.clear()
                    try:
                        async with asyncio.timeout(self.settings.runtime.poll_interval_seconds):
                            await self._wake.wait()
                    except TimeoutError:
                        pass
                    continue
                execution = asyncio.create_task(
                    self._execute_with_slot(record), name=f"orbit-task-{record.task_id}"
                )
                self._active[record.task_id] = execution
                try:
                    await execution
                except asyncio.CancelledError:
                    if self._stopping:
                        raise
                finally:
                    self._active.pop(record.task_id, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._unhealthy = True
            logger.error("任务 Worker 退出：%s", type(exc).__name__)

    async def _execute_with_slot(self, record: TaskRecord) -> None:
        async with self._execution_slots:
            await self._execute(record)

    async def _execute(self, record: TaskRecord) -> None:
        current = await self.store.get(record.task_id)
        if current is None or current.status != TaskStatus.RUNNING:
            return
        context: ExecutionContext | None = None
        try:
            principal = self.auth.principal(record.owner)
            context = ExecutionContext(
                task_id=record.task_id,
                principal=principal,
                registry=self.registry,
                trace=self.store,
                redactor=self.redactor,
                max_steps=self.settings.runtime.max_steps,
                budget_config=self.settings.runtime.effective_budget(),
                memory_config=self.settings.runtime.memory,
                recovery_config=self.settings.runtime.recovery,
                timeout_seconds=self.settings.runtime.task_timeout_seconds,
                evidence_sink=self.store,
            )
            self._contexts[record.task_id] = context
            async with asyncio.timeout(self.settings.runtime.task_timeout_seconds):
                result = await self.agent.execute(record.request, context)
            serialized = json.dumps(result.output, ensure_ascii=False, allow_nan=False).encode()
            if len(serialized) > self.settings.runtime.result_max_bytes:
                result.ok = False
                result.output = None
                result.error = Error(code="RESULT_LIMIT", message="任务汇总结果超过大小上限")
            await self.store.finish(
                record.task_id,
                TaskStatus.SUCCEEDED if result.ok else TaskStatus.FAILED,
                output=result.output,
                error=result.error,
                report=result.report,
            )
        except TimeoutError:
            await self._finish_error(
                record,
                context,
                Error(code="TASK_TIMEOUT", message="任务总执行时间超过上限"),
                "timeout",
            )
        except TraceLimitExceeded:
            await self._finish_error(
                record, context, Error(code="TRACE_LIMIT", message="任务轨迹超过上限"), "failed"
            )
        except asyncio.CancelledError:
            if self._stopping and context:
                await self._finish_error(
                    record,
                    context,
                    Error(
                        code="EXECUTION_INTERRUPTED", message="服务中断，执行结果未知，请核对后重试"
                    ),
                    "interrupted",
                )
            raise
        except Exception as exc:
            logger.error("任务 %s 执行异常：%s", record.task_id, type(exc).__name__)
            await self._finish_error(
                record,
                context,
                Error(code="TASK_INTERNAL_ERROR", message="任务执行发生内部错误"),
                "failed",
            )
        finally:
            self._contexts.pop(record.task_id, None)

    async def _finish_error(
        self, record: TaskRecord, context: ExecutionContext | None, error: Error, reason: str
    ) -> None:
        result = (
            self.agent.finalizer.failure(context.memory, context.budget, error, reason=reason)
            if context
            else None
        )
        await self.store.finish(
            record.task_id,
            TaskStatus.FAILED,
            error=error,
            output=result.output if result else None,
            report=result.report if result else None,
        )

    def catalog(self, principal: Principal) -> dict[str, Any]:
        context = ExecutionContext(
            "catalog", principal, self.registry, self.store, self.redactor, 1
        )
        return self.agent.catalog(context)

    async def _maintain(self) -> None:
        while not self._stopping:
            before = (
                datetime.now(UTC) - timedelta(days=self.settings.runtime.retention_days)
            ).isoformat()
            try:
                deleted = await self.store.prune(before)
                if deleted:
                    logger.info("清理了 %s 个超过保留期限的结束任务", deleted)
            except Exception as exc:
                logger.warning("账本维护失败：%s", type(exc).__name__)
            try:
                async with asyncio.timeout(self.settings.runtime.maintenance_interval_seconds):
                    await self._shutdown.wait()
            except TimeoutError:
                pass
