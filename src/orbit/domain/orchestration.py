"""编排层的领域契约：结果物和执行状态独立于会话、模型与具体执行器。"""

import json
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Literal

from pydantic import Field

from orbit.domain.models import Model, utc_now

ResultStatus = Literal["completed", "partial", "failed", "cancelled"]


class TaskBudgetState(Model):
    """跨 turn 持久的任务级账本；不随单轮会话预算的 reset 清空。"""

    failure_counts: dict[str, int] = Field(default_factory=dict)
    failure_window_started_at: str | None = None


class ExecutionRequest(Model):
    """一次执行尝试的结构化输入；不带会话、模型或引擎专属参数。"""

    job_id: str = Field(min_length=1, max_length=128)
    role: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)
    instructions: str = Field(default="", max_length=24000)
    task: str = Field(min_length=1, max_length=16000)
    context: dict[str, Any] = Field(default_factory=dict)
    workdir: str = Field(min_length=1, max_length=2048)
    allowed_tools: list[str] = Field(default_factory=list, max_length=32)
    resume_session_id: str | None = Field(default=None, max_length=256)


class ExecutionProgress(Model):
    """执行器上报的最近进度；不是全量日志，只保留可供 UI/调度器观察的摘要。"""

    phase: str = "running"
    message: str = ""
    session_id: str | None = None
    event_count: int = 0
    updated_at: str = Field(default_factory=utc_now)


class ExecutionCheckpoint(Model):
    """一次可回看的阶段检查点；真正可续跑的是 engine_session_id + 最近产物。"""

    sequence: int = Field(ge=1)
    attempt: int = Field(ge=1)
    phase: str = "running"
    message: str = ""
    session_id: str | None = None
    created_at: str = Field(default_factory=utc_now)


class ExternalResumeEligibility(Model):
    """外部任务能否按保存的引擎会话人工续跑的唯一判定结果。"""

    available: bool = False
    code: str | None = None
    reason: str | None = None


def external_resume_eligibility(
    *,
    executor: str,
    status: str,
    engine_session_id: str | None,
    parent_id: str | None,
) -> ExternalResumeEligibility:
    if executor != "external":
        return ExternalResumeEligibility(
            code="TASK_NOT_EXTERNAL", reason="只有外部接入任务支持从会话继续"
        )
    if parent_id is not None:
        return ExternalResumeEligibility(
            code="TASK_SCOPE", reason="目前只支持直接外部任务（根任务）的会话恢复"
        )
    if status != "failed":
        return ExternalResumeEligibility(
            code="TASK_NOT_FAILED", reason="只有失败的外部任务可以从上次会话继续"
        )
    if not engine_session_id:
        return ExternalResumeEligibility(
            code="SESSION_MISSING", reason="该任务没有可恢复的外部引擎会话"
        )
    return ExternalResumeEligibility(available=True)


ProgressCallback = Callable[[ExecutionProgress], Awaitable[None]]


def render_execution_prompt(request: ExecutionRequest) -> str:
    lines = [
        f"你是 Orbit 团队中的外部执行角色「{request.role}」。",
        f"角色职责：{request.description}",
        f"执行要求：{request.instructions}",
    ]
    if request.context.get("parent_task"):
        lines.append(f"上级任务背景：{request.context['parent_task']}")
    if request.context.get("dependency_results"):
        lines.append(
            "前置任务结果：" + json.dumps(request.context["dependency_results"], ensure_ascii=False)
        )
    lines.extend(["", "请直接完成以下任务，并给出明确的结果、变更和未完成事项：", request.task])
    return "\n".join(lines)


class ResultArtifact(Model):
    """执行者交给编排器的结构化结果。

    原始 Trace 和完整日志留在自己的存储里，编排器只消费摘要与引用，避免把整段
    会话历史反复塞回上下文。
    """

    status: ResultStatus
    summary: str = Field(default="", max_length=20000)
    artifact_refs: list[str] = Field(default_factory=list, max_length=64)
    evidence_refs: list[str] = Field(default_factory=list, max_length=64)
    unresolved: list[str] = Field(default_factory=list, max_length=32)
    created_at: str = Field(default_factory=utc_now)

    @classmethod
    def from_execution(
        cls, status: str, output: str | None, error: str | None = None
    ) -> "ResultArtifact":
        """把当前基于文本的 TeamJob 输出适配成统一结果对象。"""
        summary = (output or "").strip()
        if status == "completed":
            return cls(status="completed", summary=summary)
        if status == "cancelled":
            return cls(status="cancelled", unresolved=[error or "任务已取消"])
        if summary:
            return cls(
                status="partial",
                summary=summary,
                unresolved=[error or "执行未完成"],
            )
        return cls(status="failed", unresolved=[error or "执行失败"])

    @classmethod
    def aggregate(cls, items: Iterable[Any]) -> "ResultArtifact":
        """把一组结果物合并为编排器可见的最简摘要（保留未解决问题）。"""
        statuses: list[str] = []
        summaries: list[str] = []
        unresolved: list[str] = []
        for item in items:
            statuses.append(item.status)
            if item.summary:
                summaries.append(item.summary)
            unresolved.extend(item.unresolved)
        if statuses and all(status == "completed" for status in statuses):
            status: ResultStatus = "completed"
        elif any(status in {"completed", "partial"} for status in statuses):
            status = "partial"
        elif statuses and all(status == "cancelled" for status in statuses):
            status = "cancelled"
        else:
            status = "failed"
        return cls(status=status, summary="\n\n".join(summaries), unresolved=unresolved)


class RemoteProgressReport(Model):
    """远端接入实例上报的进度；必须携带本次领取的租约 fencing token。"""

    lease_id: str = Field(min_length=1, max_length=160)
    event: ExecutionProgress


class RemoteCompletionReport(Model):
    """远端接入实例提交的最终结果物与会话标识。"""

    lease_id: str = Field(min_length=1, max_length=160)
    artifact: ResultArtifact
    engine_session_id: str | None = Field(default=None, max_length=256)


class RemoteHeartbeat(Model):
    """远端 worker 心跳续租；租约失效时由服务端拒绝续租。"""

    lease_id: str = Field(min_length=1, max_length=160)
