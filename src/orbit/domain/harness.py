"""Python Harness 的持久化契约；授权与执行状态均不能由模型自由修改。"""

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, model_validator

from orbit.domain.models import Action, Model, ModelUsage, Principal, ToolResult, utc_now

HARNESS_TOOL_NAMES = frozenset(
    {
        "activate_skill",
        "load_skill",
        "read_skill_resource",
        "run_skill_script",
        "ask_user",
        "read_history",
        "update_plan",
        "save_memory",
        "read_memory",
        "schedule_task",
        "cancel_schedule",
        "spawn_subagent",
        "wait_subagent",
        "send_message",
        "read_messages",
    }
)


def identifier(prefix: str) -> str:
    return prefix + "_" + uuid4().hex


def validate_request_key(value: str) -> None:
    if not 1 <= len(value) <= 128 or not value.isascii() or not value.isprintable():
        raise HarnessError("INVALID_REQUEST_ID", "请求 ID 必须是 1–128 个可打印 ASCII 字符")


def digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


class HarnessError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class TurnStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    EXECUTING = "executing"
    WAITING = "waiting"
    WAITING_CHILDREN = "waiting_children"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"
    FAILED = "failed"


TERMINAL_TURNS = {
    TurnStatus.COMPLETED,
    TurnStatus.INTERRUPTED,
    TurnStatus.CANCELLED,
    TurnStatus.FAILED,
}


class TurnLimits(Model):
    max_model_calls: int = Field(default=100, ge=1, le=1000)
    max_output_tokens: int = Field(default=256000, ge=256, le=10000000)
    max_output_tokens_per_call: int = Field(default=8192, ge=64, le=32768)
    summary_tokens: int = Field(default=512, ge=128, le=2048)
    max_tool_calls: int = Field(default=200, ge=1, le=1000)
    max_errors: int = Field(default=8, ge=1, le=100)
    max_no_progress_calls: int = Field(default=4, ge=1, le=50)
    timeout_seconds: float = Field(default=120, gt=0, le=86400)

    @model_validator(mode="after")
    def validate_reserve(self) -> "TurnLimits":
        if self.max_output_tokens < self.summary_tokens + 128:
            raise ValueError("输出预算必须容纳收尾预留和至少一次工作请求")
        return self


class TurnUsage(Model):
    model_calls: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_calls: int = 0
    errors: int = 0
    elapsed_seconds: float = 0
    summary_started: bool = False
    reservation: ModelUsage | None = None


class FamilyUsage(Model):
    model_calls: int = 0
    tool_calls: int = 0
    output_tokens: int = 0
    reserved_output_tokens: int = 0
    summary_started: bool = False


class AgentDefinition(Model):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    instructions: str = Field(min_length=1, max_length=32000)
    tools: list[str] = Field(default_factory=list, max_length=128)
    skills: list[str] = Field(default_factory=list, max_length=32)
    approvals: Literal["writes", "always", "never"] = "writes"
    planning: bool = False
    memory: bool = False
    scheduling: bool = False
    subagents: list[str] = Field(default_factory=list, max_length=8)
    limits: TurnLimits = Field(default_factory=TurnLimits)

    @model_validator(mode="after")
    def unique_names(self) -> "AgentDefinition":
        if len(set(self.tools)) != len(self.tools) or len(set(self.skills)) != len(self.skills):
            raise ValueError("工具和 Skill 名称不能重复")
        if not self.instructions.strip():
            raise ValueError("Agent 指令不能为空白")
        return self

    @property
    def fingerprint(self) -> str:
        return digest(self.model_dump(mode="json"))


class QueuedCall(Model):
    id: str = Field(default_factory=lambda: identifier("call"))
    action: Action
    status: Literal["queued", "started"] = "queued"
    fingerprint: str | None = None
    attempts: int = Field(default=1, ge=1, le=5)
    effect_hash: str | None = None


class HistoryItem(Model):
    sequence: int = 0
    turn_id: str
    kind: Literal["user", "assistant", "tool", "notice"]
    text: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    call_id: str | None = None
    effect_hash: str | None = None
    output_hash: str | None = None
    action: Action | None = None
    result: ToolResult | None = None
    calls: list[QueuedCall] = Field(default_factory=list)
    ts: str = Field(default_factory=utc_now)


class TurnRecord(Model):
    id: str = Field(default_factory=lambda: identifier("turn"))
    submission_id: str
    text: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    status: TurnStatus = TurnStatus.QUEUED
    queue: list[QueuedCall] = Field(default_factory=list)
    usage: TurnUsage = Field(default_factory=TurnUsage)
    final_output: str | None = None
    stop_reason: str | None = None
    last_observation_hash: str | None = None
    no_progress_calls: int = 0
    created_at: str = Field(default_factory=utc_now)


class Interaction(Model):
    id: str = Field(default_factory=lambda: identifier("interaction"))
    turn_id: str
    session_id: str = ""
    kind: Literal["approval", "question"] = "approval"
    call: QueuedCall
    fingerprint: str
    question: str | None = None
    options: list[str] = Field(default_factory=list)
    response: Literal["allow_once", "allow_session", "deny", "answer"] | None = None
    obsolete: bool = False
    answer: str | None = None
    actor: str | None = None
    created_at: str = Field(default_factory=utc_now)


class ApprovalGrant(Model):
    id: str = Field(default_factory=lambda: identifier("grant"))
    tool: str
    fingerprint: str


class PlanStep(Model):
    step: str = Field(min_length=1, max_length=1000)
    status: Literal["pending", "in_progress", "completed"]


class ScheduleRecord(Model):
    id: str = Field(default_factory=lambda: identifier("schedule"))
    text: str = Field(min_length=1, max_length=8000)
    due_at: str
    interval_seconds: int | None = Field(default=None, ge=60, le=31536000)
    max_runs: int = Field(default=1, ge=1, le=1000)
    runs: int = 0
    enabled: bool = True
    last_turn_id: str | None = None
    pause_reason: str | None = None

    @model_validator(mode="after")
    def validate_time(self) -> "ScheduleRecord":
        value = datetime.fromisoformat(self.due_at)
        if value.tzinfo is None:
            raise ValueError("调度时间必须带时区")
        self.due_at = value.astimezone(UTC).isoformat()
        if not self.text.strip():
            raise ValueError("调度任务不能为空白")
        if self.max_runs > 1 and self.interval_seconds is None:
            raise ValueError("重复调度必须设置执行间隔")
        return self


class ChildReference(Model):
    session_id: str
    turn_id: str
    call_id: str
    parent_turn_id: str = ""


class SessionRecord(Model):
    id: str = Field(default_factory=lambda: identifier("session"))
    owner: str
    agent: AgentDefinition
    principal: Principal
    revision: int = 0
    closed: bool = False
    turn: TurnRecord | None = None
    interactions: list[Interaction] = Field(default_factory=list)
    grants: list[ApprovalGrant] = Field(default_factory=list)
    loaded_skills: dict[str, dict[str, Any]] = Field(default_factory=dict)
    disabled_skills: list[str] = Field(default_factory=list, max_length=32)
    history: list[HistoryItem] = Field(default_factory=list)
    compacted_through: int = 0
    summary: str = ""
    plan: list[PlanStep] = Field(default_factory=list, max_length=32)
    memories: dict[str, str] = Field(default_factory=dict)
    schedules: list[ScheduleRecord] = Field(default_factory=list, max_length=32)
    children: list[ChildReference] = Field(default_factory=list, max_length=8)
    parent_session_id: str | None = None
    root_session_id: str | None = None
    root_turn_id: str | None = None
    waiting_child_id: str | None = None
    depth: int = Field(default=0, ge=0, le=4)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)


class HarnessEvent(Model):
    session_id: str
    turn_id: str | None = None
    cursor: int
    kind: str
    data: dict[str, Any] = Field(default_factory=dict)
    ts: str = Field(default_factory=utc_now)


class GenerationRequest(Model):
    text: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    instructions: str
    catalog: dict[str, Any]
    history: list[dict[str, Any]]
    max_output_tokens: int
    summary_only: bool = False


class Generation(Model):
    text: str | None = None
    actions: list[Action] = Field(default_factory=list, max_length=32)
    usage: ModelUsage | None = None
    finish_reason: str | None = None
    call_ids: list[str] = Field(default_factory=list, max_length=32)


class ModelStreamChunk(Model):
    kind: Literal["text_delta", "reasoning_delta", "generation"]
    text: str | None = None
    generation: Generation | None = None


class RunResult(Model):
    session_id: str
    turn: TurnRecord
    interruptions: list[Interaction] = Field(default_factory=list)


def interrupt_calls(session: SessionRecord) -> int:
    """开始记录没有结果时公开不确定性，禁止重置成可重试的队列项。"""
    turn = session.turn
    if turn is None:
        return 0
    started = [call for call in turn.queue if call.status == "started"]
    for call in started:
        session.history.append(
            HistoryItem(
                turn_id=turn.id,
                kind="tool",
                call_id=call.id,
                action=call.action,
                effect_hash=call.effect_hash,
                result=ToolResult.failure(
                    "TOOL_OUTCOME_UNKNOWN", "工具已开始但没有持久化结果，请核对原环境；不能自动重试"
                ),
            )
        )
    turn.queue = [call for call in turn.queue if call.status != "started"]
    return len(started)
