"""个人团队的配置、派单和页面输入契约，与具体运行时解耦。"""

from typing import Any, Literal

from pydantic import Field, field_validator

from orbit.domain.harness import TurnLimits, identifier
from orbit.domain.models import Model, utc_now
from orbit.domain.orchestration import (
    ExecutionCheckpoint,
    ExecutionProgress,
    ResultArtifact,
    TaskBudgetState,
)

AssetKind = Literal["skill", "mcp", "agent"]
JobStatus = Literal[
    "queued", "running", "waiting", "waiting_permission", "completed", "failed", "cancelled"
]
JOB_TERMINAL = frozenset({"completed", "failed", "cancelled"})


class TeamError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code, self.status = code, status


class AssetRecord(Model):
    id: str
    owner: str
    kind: AssetKind
    revision: int = Field(ge=1)
    enabled: bool = True
    data: dict[str, Any]
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)


class SkillRegistration(Model):
    path: str = Field(min_length=1, max_length=2048)


class SkillEdit(Model):
    revision: int = Field(ge=1)
    content: str = Field(min_length=1, max_length=262144)


class AssetToggle(Model):
    revision: int = Field(ge=1)
    enabled: bool


class McpRegistration(Model):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(min_length=1, max_length=2048)
    credential_env: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]+$")
    revision: int | None = Field(default=None, ge=1)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称不能为空")
        return value.strip()


class McpToolPolicy(Model):
    revision: int = Field(ge=1)
    permissions: dict[str, Literal["readonly", "writable"]]


class EmployeeConfig(Model):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)
    instructions: str = Field(min_length=1, max_length=24000)
    personal: bool = False
    # 由接入实例自动创建的角色；派单时会路由到绑定它的已连接外部实例。
    external: bool = False
    skills: list[str] = Field(default_factory=list, max_length=32)
    mcp: dict[str, list[str]] = Field(default_factory=dict, max_length=32)
    tools: list[str] = Field(default_factory=list, max_length=128)
    delegates: list[str] = Field(default_factory=list, max_length=16)
    approvals: Literal["writes", "always"] = "writes"
    limits: TurnLimits = Field(default_factory=TurnLimits)
    revision: int | None = Field(default=None, ge=1)

    @field_validator("name", "instructions")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("名称和职责不能为空")
        return value.strip()

    @field_validator("skills", "tools", "delegates")
    @classmethod
    def unique(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("能力引用不能重复")
        return value


class TeamSubmission(Model):
    text: str = Field(min_length=1, max_length=16000)
    request_id: str = Field(min_length=1, max_length=128)
    agent_id: str | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)


class TeamJob(Model):
    id: str = Field(default_factory=lambda: identifier("work"))
    owner: str
    agent_id: str
    agent_revision: int
    request_id: str
    # 语义工作标识：同一根任务下同角色、同任务文本的进行中派单复用同一个工作项。
    work_key: str | None = Field(default=None, max_length=128)
    request_fingerprint: str | None = None
    text: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    kind: Literal["conversation", "employee", "continuation"] = "conversation"
    parent_id: str | None = None
    root_id: str | None = None
    dependencies: list[str] = Field(default_factory=list)
    status: JobStatus = "queued"
    waiting_for: Literal["question", "approval", "employee", "permission"] | None = None
    session_id: str | None = None
    turn_id: str | None = None
    snapshot: dict[str, Any] = Field(default_factory=dict)
    output: str | None = None
    error: str | None = None
    # 编排器消费的结构化结果；output 保留为原始文本兼容字段。
    artifact: ResultArtifact | None = None
    budget_state: TaskBudgetState = Field(default_factory=TaskBudgetState)
    progress: ExecutionProgress | None = None
    checkpoints: list[ExecutionCheckpoint] = Field(default_factory=list, max_length=32)
    engine_session_id: str | None = None
    budget_started_at: str | None = None
    permission_request: dict[str, Any] | None = None
    revision: int = 1
    attempt: int = 1
    notified: bool = False
    budget_session_id: str | None = None
    budget_turn_id: str | None = None
    previous_sessions: list[str] = Field(default_factory=list)
    # orbit = Orbit 自己运行；external = 交给绑定的远端接入实例领取执行。
    executor: Literal["orbit", "external"] = "orbit"
    installation_id: str | None = None
    lease_id: str | None = Field(default=None, max_length=160)
    leased_at: str | None = None
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)


class TeamEvent(Model):
    cursor: int
    owner: str
    kind: str
    subject_id: str
    data: dict[str, Any]
    created_at: str
