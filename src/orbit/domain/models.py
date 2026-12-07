"""跨模块的契约；执行错误使用稳定错误码，展示文字不参与业务判断。"""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Error(Model):
    code: str
    message: str
    retryable: bool = False


class ToolResult(Model):
    ok: bool
    output: Any = None
    error: Error | None = None
    elapsed_ms: int = 0
    report: "TaskReport | None" = None
    evidence_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    cached: bool = False

    @classmethod
    def failure(cls, code: str, message: str, *, retryable: bool = False) -> "ToolResult":
        return cls(ok=False, error=Error(code=code, message=message, retryable=retryable))


class Principal(Model):
    name: str
    allowed_tools: list[str] = Field(default_factory=lambda: ["*"])
    allow_writes: bool = False
    allowed_skills: list[str] = Field(default_factory=lambda: ["*"])


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = {TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELLED}


class TaskRequest(Model):
    task: str = Field(min_length=1, max_length=8000)
    inputs: dict[str, Any] = Field(default_factory=dict)
    skill: str | None = None
    tool: str | None = None
    workflow: str | None = None

    @model_validator(mode="after")
    def check_route(self) -> "TaskRequest":
        if not self.task.strip():
            raise ValueError("任务描述不能为空白")
        if sum(bool(value) for value in (self.skill, self.tool, self.workflow)) > 1:
            raise ValueError("skill、tool 和 workflow 只能指定一个")
        return self


class TaskRecord(Model):
    task_id: str
    trace_id: str
    owner: str
    request: TaskRequest
    status: TaskStatus
    created_at: str
    updated_at: str
    output: Any = None
    error: Error | None = None
    report: "TaskReport | None" = None


class TaskSummary(Model):
    task_id: str
    trace_id: str
    task: str
    status: TaskStatus
    created_at: str
    updated_at: str


class TraceEvent(Model):
    trace_id: str
    task_id: str
    sequence: int
    ts: str
    event_type: str
    step: int = 0
    call_id: str | None = None
    skill: str | None = None
    workflow: str | None = None
    tool: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class Action(Model):
    kind: Literal[
        "tool", "skill", "workflow", "skill_resource", "skill_script", "evidence", "final"
    ]
    name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    answer: str | None = None
    completed: bool = True
    resolves: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def check_action(self) -> "Action":
        if self.kind == "final":
            if not self.answer or not self.answer.strip():
                raise ValueError("final 必须包含非空 answer")
        elif not self.name:
            raise ValueError("工具或 Skill 动作必须包含 name")
        return self


class ModelUsage(Model):
    input_tokens: int = Field(ge=0, le=1000000000)
    output_tokens: int = Field(ge=0, le=1000000000)
    estimated: bool = False


class BudgetUsage(Model):
    turns: int = 0
    model_calls: int = 0
    tool_calls: int = 0
    recovery_attempts: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_calls: int = 0
    elapsed_seconds: float = 0
    remaining_seconds: float = 0
    remaining_turns: int = 0
    remaining_model_calls: int = 0
    remaining_tool_calls: int = 0
    remaining_recovery_attempts: int = 0
    remaining_tokens: int = 0
    usage_complete: bool = True


class Evidence(Model):
    evidence_id: str
    tool: str
    call_id: str
    step: int
    output_hash: str
    excerpt: str
    sources: list[str] = Field(default_factory=list)


class CompletedStep(Model):
    kind: str
    name: str
    evidence_ids: list[str] = Field(default_factory=list)


class TaskReport(Model):
    completed: bool
    termination_reason: str
    answer: str
    completed_steps: list[CompletedStep] = Field(default_factory=list)
    completed_steps_total: int = 0
    evidence: list[Evidence] = Field(default_factory=list)
    unfinished: list[str] = Field(default_factory=list)
    usage: BudgetUsage = Field(default_factory=BudgetUsage)
    activated_skills: list[str] = Field(default_factory=list)


ToolResult.model_rebuild()
TaskRecord.model_rebuild()
