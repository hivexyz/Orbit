"""远端接入组件上的任务 worker：领取任务，在远端执行引擎，再回传结果。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

from orbit.application.external_executor import (
    ClaudeCodeExecutor,
    CodexExecutor,
    ExecutionCancelled,
    TraeCliExecutor,
)
from orbit.domain.orchestration import ExecutionProgress, ExecutionRequest, ResultArtifact
from orbit.domain.ports import ExecutionBackend
from orbit.installation.client import ClientError, OrbitClient

log = logging.getLogger(__name__)


def default_executor(engine: str) -> ExecutionBackend | None:
    """按接入引擎选择本机执行器；未注册的引擎返回 None。"""
    if engine == "claude-code":
        return cast(ExecutionBackend, ClaudeCodeExecutor())
    if engine == "trae-cli":
        return cast(ExecutionBackend, TraeCliExecutor())
    if engine == "codex-cli":
        return cast(ExecutionBackend, CodexExecutor())
    return None


class ExecutionWorker:
    """单实例顺序执行；不占入站端口，由远端组件主动领取。"""

    def __init__(
        self,
        component: Any,
        executor: ExecutionBackend | None = None,
        heartbeat_interval: float = 15.0,
    ) -> None:
        self.component = component
        self.client: OrbitClient = component.client
        self.executor = executor if executor is not None else default_executor(component.engine)
        profile = getattr(component, "profile", {})
        if isinstance(profile, dict) and profile.get("heartbeat_interval_seconds") is not None:
            heartbeat_interval = float(profile["heartbeat_interval_seconds"])
        self.heartbeat_interval = max(0.01, float(heartbeat_interval))

    async def _heartbeat(self, job_id: str, lease_id: str, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                answer = self.client.heartbeat_execution(job_id, lease_id)
            except ClientError as exc:
                if exc.status in {403, 404, 409}:
                    raise ExecutionCancelled() from exc
                log.warning("上报任务心跳失败：%s", exc)
            else:
                if answer.get("cancelled") or answer.get("accepted") is False:
                    raise ExecutionCancelled()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.heartbeat_interval)
                return
            except TimeoutError:
                continue

    async def _execute(
        self, job_id: str, lease_id: str, request: ExecutionRequest
    ) -> tuple[ResultArtifact, str | None]:
        session_id: str | None = None

        async def on_event(event: ExecutionProgress) -> None:
            nonlocal session_id
            if event.session_id:
                session_id = event.session_id
            try:
                answer = self.client.report_execution_progress(
                    job_id, lease_id, event.model_dump(mode="json")
                )
            except ClientError as exc:
                if exc.status in {403, 404, 409}:
                    raise ExecutionCancelled() from exc
                raise
            if answer.get("cancelled") or answer.get("accepted") is False:
                raise ExecutionCancelled()

        assert self.executor is not None
        stop = asyncio.Event()
        heartbeat_task = asyncio.create_task(self._heartbeat(job_id, lease_id, stop))
        execution_task = asyncio.create_task(self.executor.execute(request, on_event=on_event))
        try:
            done, _ = await asyncio.wait(
                {heartbeat_task, execution_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if heartbeat_task in done:
                if heartbeat_task.cancelled():
                    raise ExecutionCancelled()
                error = heartbeat_task.exception()
                if error is not None:
                    raise error
            artifact = await execution_task
            return artifact, session_id
        finally:
            stop.set()
            for task in (heartbeat_task, execution_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(heartbeat_task, execution_task, return_exceptions=True)

    def _complete(
        self, job_id: str, lease_id: str, artifact: ResultArtifact, session_id: str | None
    ) -> str:
        try:
            self.client.complete_execution(
                job_id,
                lease_id,
                artifact.model_dump(mode="json"),
                session_id,
            )
        except ClientError as exc:
            # 服务端已取消/超时：本地进程已停止，迟到的结果不需要再覆盖终态。
            if exc.status == 409:
                return "expired"
            raise
        return artifact.status

    def run_once(self) -> dict[str, Any] | None:
        """领取一条任务并执行到结束；没有任务时返回 None。"""
        execution = self.client.claim_execution().get("execution")
        if not isinstance(execution, dict):
            return None
        job_id = str(execution["job_id"])
        lease_id = str(execution["lease_id"])
        try:
            request = ExecutionRequest.model_validate(execution["request"])
            if self.executor is None:
                artifact = ResultArtifact(
                    status="failed",
                    unresolved=[f"接入组件 worker 尚不支持引擎：{self.component.engine}"],
                )
                session_id = None
            else:
                artifact, session_id = asyncio.run(self._execute(job_id, lease_id, request))
        except ExecutionCancelled:
            return {"job_id": job_id, "status": "cancelled"}
        except Exception as exc:
            log.exception("远端任务执行失败：%s", job_id)
            artifact = ResultArtifact(status="failed", unresolved=[f"远端执行异常：{exc}"])
            session_id = None
        return {"job_id": job_id, "status": self._complete(job_id, lease_id, artifact, session_id)}
