"""远端接入组件上的任务 worker：领取任务，在远端执行引擎，再回传结果。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from orbit.application.external_executor import ClaudeCodeExecutor, ExecutionCancelled
from orbit.domain.orchestration import ExecutionProgress, ExecutionRequest, ResultArtifact
from orbit.installation.client import ClientError, OrbitClient

log = logging.getLogger(__name__)


class ExecutionWorker:
    """单实例顺序执行；不占入站端口，由远端组件主动领取。"""

    def __init__(self, component: Any) -> None:
        self.component = component
        self.client: OrbitClient = component.client
        self.executor = ClaudeCodeExecutor()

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

        artifact = await self.executor.execute(request, on_event=on_event)
        return artifact, session_id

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
            if self.component.engine != "claude-code":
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
