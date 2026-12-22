"""V2 接入、trace、集中学习、Skill 发布与分发的领域契约。

这些对象都带用户范围；身份、授权和版本由服务端解析，模型或事件正文不能自行声明。
"""

from typing import Any, Literal

from pydantic import Field, field_validator

from orbit.domain.harness import identifier
from orbit.domain.models import Model, utc_now
from orbit.domain.team import TeamError

TRACE_SCHEMA_VERSION = "1"
SUPPORTED_ENGINES = frozenset({"claude-code", "trae-cli", "codex-cli"})
ENGINE_ALIASES = {
    "claude": "claude-code",
    "claude-code": "claude-code",
    "traex": "trae-cli",
    "traecli": "trae-cli",
    "trae-cli": "trae-cli",
    "codex": "codex-cli",
    "codex-cli": "codex-cli",
}


def normalize_engine(engine: str) -> str:
    value = engine.strip().lower()
    return ENGINE_ALIASES.get(value, value)


# 学习、验证和分发自身的运行不能再次触发自动学习，避免循环。
EXCLUDED_RUN_ORIGINS = frozenset({"learning", "validation", "distribution"})

RunOrigin = Literal["external", "orbit_employee", "learning", "validation", "distribution"]
RunStatus = Literal["active", "waiting", "completed", "failed", "cancelled"]
RunCompleteness = Literal["collecting", "complete", "incomplete", "settled_incomplete"]
ConnectionState = Literal["registered", "connected", "disconnected"]
CandidateStatus = Literal[
    "draft",
    "validation_failed",
    "awaiting_review",
    "needs_remerge",
    "published",
    "rejected",
    "merged",
]
BindingSyncStatus = Literal[
    "pending", "downloaded", "installed", "failed", "conflict", "revoked", "cleaned", "notified"
]
DeliveryStatus = Literal[
    "pending",
    "downloaded",
    "installed",
    "notified",
    "failed",
    "conflict",
    "superseded",
    "cancelled",
]


class AgentInstallation(Model):
    """一个接入实例；owner 与 agent 由管理端绑定，组件只能凭自己的凭据操作。"""

    id: str = Field(default_factory=lambda: identifier("install"))
    owner: str
    name: str = Field(min_length=1, max_length=80)
    engine: str = Field(min_length=1, max_length=64)
    agent_id: str = Field(min_length=1, max_length=128)
    workdir: str | None = Field(default=None, max_length=2048)
    web_access: bool = False
    enabled: bool = True
    connection_state: ConnectionState = "registered"
    engine_version: str | None = Field(default=None, max_length=128)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    connectivity: dict[str, Any] = Field(default_factory=lambda: {"verified": False})
    config_state: dict[str, Any] = Field(default_factory=dict)
    active_run_ids: list[str] = Field(default_factory=list, max_length=128)
    token_prefix: str = ""
    last_seen_at: str | None = None
    revision: int = Field(default=1, ge=1)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("接入实例名称不能为空")
        return value.strip()


class RunReceipt(Model):
    """终态回执只描述本次执行终态，不代替用户业务验收。"""

    status: Literal["completed", "failed", "cancelled"]
    last_sequence: int = Field(ge=1)
    occurred_at: str = Field(min_length=1, max_length=64)
    summary: str | None = Field(default=None, max_length=8000)
    reason: str | None = Field(default=None, max_length=4000)
    usage: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[dict[str, Any]] = Field(default_factory=list, max_length=128)
    used_skills: list[dict[str, Any]] = Field(default_factory=list, max_length=32)
    verification: dict[str, Any] = Field(default_factory=dict)


class ExternalRun(Model):
    """一次执行尝试；外部会话与内部员工任务都落成同一种可关联记录。"""

    id: str = Field(default_factory=lambda: identifier("run"))
    owner: str
    agent_id: str
    installation_id: str
    task_id: str | None = None
    origin: RunOrigin = "external"
    goal: str = Field(default="", max_length=16000)
    engine_session_id: str | None = Field(default=None, max_length=256)
    engine_turn_id: str | None = Field(default=None, max_length=256)
    resumed_from_run_id: str | None = None
    status: RunStatus = "active"
    waiting_for: str | None = Field(default=None, max_length=128)
    receipt: RunReceipt | None = None
    sealed: bool = False
    completeness: RunCompleteness = "collecting"
    last_contiguous_sequence: int = 0
    max_sequence: int = 0
    missing_sequences: list[int] = Field(default_factory=list)
    approved_skills: list[dict[str, Any]] = Field(default_factory=list)
    local_manifest: list[dict[str, Any]] = Field(default_factory=list)
    used_skills: list[dict[str, Any]] = Field(default_factory=list)
    unknown_tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    feedback_ids: list[str] = Field(default_factory=list)
    artifact_refs: list[dict[str, Any]] = Field(default_factory=list)
    finalized: bool = False
    finalized_at: str | None = None
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    sealed_at: str | None = None
    revision: int = Field(default=1, ge=1)


class TraceEventInput(Model):
    """组件上报的 trace 事件契约。"""

    schema_version: str = TRACE_SCHEMA_VERSION
    event_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=128)
    sequence: int = Field(ge=1)
    kind: str = Field(min_length=1, max_length=64)
    occurred_at: str = Field(min_length=1, max_length=64)
    engine_session_id: str | None = Field(default=None, max_length=256)
    engine_turn_id: str | None = Field(default=None, max_length=256)
    call_id: str | None = Field(default=None, max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_refs: list[dict[str, Any]] = Field(default_factory=list, max_length=128)

    @field_validator("event_id")
    @classmethod
    def valid_event_id(cls, value: str) -> str:
        if not value.isascii() or not value.isprintable():
            raise ValueError("event_id 必须是可打印 ASCII 字符串")
        return value

    @field_validator("kind")
    @classmethod
    def valid_kind(cls, value: str) -> str:
        if (
            not value
            or not value[0].isalpha()
            or not all(ch.isalnum() or ch in "_.-" for ch in value)
        ):
            raise ValueError("事件 kind 格式无效")
        return value


class RunTraceEvent(TraceEventInput):
    received_at: str = Field(default_factory=utc_now)


class TaskFeedback(Model):
    """用户对已封存执行记录的验收、退回或纠正；独立追加，不修改原 trace。"""

    id: str = Field(default_factory=lambda: identifier("feedback"))
    owner: str
    run_id: str
    verdict: Literal["accepted", "rejected", "corrected"]
    comment: str = Field(default="", max_length=4000)
    category: Literal["method", "transient", "permission", "preference", "other"] | None = None
    alternative: str | None = Field(default=None, max_length=4000)
    skill_id: str | None = None
    actor: str | None = None
    created_at: str = Field(default_factory=utc_now)


class LearningJob(Model):
    id: str = Field(default_factory=lambda: identifier("learning"))
    owner: str
    skill_id: str
    base_release_id: str
    base_version: int = Field(ge=1)
    policy_version: str = "1"
    trigger_kind: str = "manual"
    input_watermark: dict[str, Any] = Field(default_factory=dict)
    input_fingerprint: str
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    outcome: (
        Literal["no_change", "insufficient_evidence", "candidate", "candidate_merged", "error"]
        | None
    ) = None
    diagnosis: Literal["method_defect", "transient_failure", "permission_issue", "none"] | None = (
        None
    )
    candidate_id: str | None = None
    reason: str | None = Field(default=None, max_length=8000)
    engine: str = "heuristic"
    error: str | None = Field(default=None, max_length=4000)
    usage: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str = Field(default_factory=utc_now)


class ValidationCaseResult(Model):
    case_id: str
    kind: Literal["problem", "typical"]
    passed: bool
    source_run_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class CandidateValidation(Model):
    passed: bool = False
    format_ok: bool = False
    sources_ok: bool = False
    behavior_ok: bool = False
    baseline_missing: bool = False
    dependency_change: bool = False
    permission_change: bool = False
    errors: list[str] = Field(default_factory=list)
    problem_cases: list[ValidationCaseResult] = Field(default_factory=list)
    typical_cases: list[ValidationCaseResult] = Field(default_factory=list)
    comparison: dict[str, Any] = Field(default_factory=dict)
    isolated: bool = True
    production_replay: bool = False
    checked_at: str | None = None


class SkillCandidate(Model):
    id: str = Field(default_factory=lambda: identifier("candidate"))
    owner: str
    skill_id: str
    base_release_id: str
    base_version: int = Field(ge=1)
    base_content_hash: str
    status: CandidateStatus = "draft"
    proposed_content: str = Field(min_length=1, max_length=262144)
    proposed_content_hash: str
    diff: str = Field(default="", max_length=524288)
    edit: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=8000)
    applicability: str = Field(default="", max_length=4000)
    affected_resources: list[str] = Field(default_factory=list)
    expected_benefit: str = Field(default="", max_length=4000)
    validation_plan: str = Field(default="", max_length=4000)
    source_run_ids: list[str] = Field(default_factory=list)
    source_feedback_ids: list[str] = Field(default_factory=list)
    source_event_ids: list[str] = Field(default_factory=list)
    job_ids: list[str] = Field(default_factory=list)
    category: str = "method_defect"
    validation: CandidateValidation = Field(default_factory=CandidateValidation)
    publication_decision: dict[str, Any] = Field(default_factory=dict)
    merge_notes: list[str] = Field(default_factory=list)
    published_release_id: str | None = None
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    revision: int = Field(default=1, ge=1)


class SkillState(Model):
    """一个 Skill 的发布策略、当前正式版和暂停状态。"""

    owner: str
    skill_id: str
    current_release_id: str | None = None
    publication_policy: Literal["review", "auto_validated"] = "review"
    paused: bool = False
    policy_version: str = "1"
    updated_at: str = Field(default_factory=utc_now)
    revision: int = Field(default=1, ge=1)


class SkillRelease(Model):
    """不可变发布包；恢复旧内容会创建新的发布记录，不覆盖历史。"""

    id: str = Field(default_factory=lambda: identifier("release"))
    owner: str
    skill_id: str
    version: int = Field(ge=1)
    name: str
    description: str
    package_dir: str
    package_hash: str
    content_hash: str
    content: str
    resources: list[str] = Field(default_factory=list)
    files: list[dict[str, Any]] = Field(default_factory=list)
    parent_release_id: str | None = None
    base_release_id: str | None = None
    candidate_id: str | None = None
    restored_from_release_id: str | None = None
    origin: Literal["initial", "manual", "candidate", "rollback"] = "initial"
    reason: str = Field(default="", max_length=4000)
    source_run_ids: list[str] = Field(default_factory=list)
    publication_policy: str = "manual"
    created_at: str = Field(default_factory=utc_now)


class SkillBinding(Model):
    """某个接入实例实际部署的 Skill、更新策略和回执；授权另行判断。"""

    id: str = Field(default_factory=lambda: identifier("binding"))
    owner: str
    agent_id: str
    installation_id: str
    skill_id: str
    update_policy: Literal["follow", "fixed"] = "follow"
    target_release_id: str | None = None
    target_version: int | None = None
    installed_release_id: str | None = None
    installed_version: int | None = None
    last_used_release_id: str | None = None
    last_used_version: int | None = None
    last_used_run_id: str | None = None
    last_used_at: str | None = None
    sync_status: BindingSyncStatus = "pending"
    available_release_id: str | None = None
    available_version: int | None = None
    receipt_at: str | None = None
    error: str | None = Field(default=None, max_length=4000)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    revision: int = Field(default=1, ge=1)


class DeliveryJob(Model):
    """持久化分发任务；重试按安装关系和目标版本去重。"""

    id: str = Field(default_factory=lambda: identifier("delivery"))
    owner: str
    binding_id: str
    installation_id: str
    skill_id: str
    release_id: str
    release_version: int = Field(ge=1)
    action: Literal["deliver", "notify"] = "deliver"
    status: DeliveryStatus = "pending"
    attempts: int = Field(default=0, ge=0, le=1000)
    error: str | None = Field(default=None, max_length=4000)
    package_hash: str | None = None
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    downloaded_at: str | None = None
    installed_at: str | None = None
    notified_at: str | None = None


class LearningRequest(Model):
    """学习引擎的只读输入；由服务端固定输入水位后构造。"""

    owner: str
    skill_id: str
    skill_name: str
    skill_description: str
    base_release_id: str
    base_version: int
    base_content: str
    base_files: list[dict[str, Any]] = Field(default_factory=list)
    policy_version: str = "1"
    trigger_kind: str = "manual"
    signals: list[dict[str, Any]] = Field(default_factory=list)
    runs: list[dict[str, Any]] = Field(default_factory=list)
    feedback: list[dict[str, Any]] = Field(default_factory=list)
    previous_candidate: dict[str, Any] | None = None


class LearningDecision(Model):
    outcome: Literal["no_change", "insufficient_evidence", "candidate"]
    diagnosis: Literal["method_defect", "transient_failure", "permission_issue", "none"] = "none"
    reason: str = Field(min_length=1, max_length=8000)
    revised_content: str | None = None
    edit: dict[str, Any] = Field(default_factory=dict)
    applicability: str = Field(default="", max_length=4000)
    affected_resources: list[str] = Field(default_factory=list)
    expected_benefit: str = Field(default="", max_length=4000)
    validation_plan: str = Field(default="", max_length=4000)
    source_run_ids: list[str] = Field(default_factory=list)
    source_feedback_ids: list[str] = Field(default_factory=list)
    source_event_ids: list[str] = Field(default_factory=list)
    category: str = "method_defect"
    usage: dict[str, Any] = Field(default_factory=dict)


class OutboxEvent(Model):
    """运行终态或反馈的持久化事件；与终态状态在同一事务提交。"""

    cursor: int
    owner: str
    run_id: str
    kind: Literal["run_terminal", "feedback"]
    payload: dict[str, Any] = Field(default_factory=dict)
    status: Literal["pending", "processed"] = "pending"
    created_at: str = Field(default_factory=utc_now)


class InstallationRegistration(Model):
    name: str = Field(min_length=1, max_length=80)
    engine: str = Field(min_length=1, max_length=64)
    # 省略 agent_id 时，服务端会为这次接入创建一个同名外部 Agent。
    agent_id: str | None = Field(default=None, min_length=1, max_length=128)
    # 新建外部角色时的职责描述、执行要求和工作目录。
    description: str = Field(default="", max_length=1000)
    instructions: str | None = Field(default=None, max_length=24000)
    workdir: str | None = Field(default=None, max_length=2048)
    # 新 Agent 的初始 Skill 授权；同时以“跟随更新”绑定到这个接入实例。
    skills: list[str] = Field(default_factory=list, max_length=32)

    @field_validator("name")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("接入实例名称不能为空")
        return value.strip()

    @field_validator("skills")
    @classmethod
    def unique_skills(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


class InstallationSkillsUpdate(Model):
    """实例卡片修改 Skill：写入绑定 Agent 的授权，并补齐该实例的安装关系。"""

    agent_revision: int = Field(ge=1)
    skills: list[str] = Field(default_factory=list, max_length=32)
    workdir: str | None = Field(default=None, max_length=2048)
    web_access: bool | None = None

    @field_validator("skills")
    @classmethod
    def unique_skills(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(value))


class InstallationProbe(Model):
    nonce: str = Field(min_length=1, max_length=128)
    engine_version: str | None = Field(default=None, max_length=128)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    config_state: dict[str, Any] = Field(default_factory=dict)
    active_run_ids: list[str] = Field(default_factory=list, max_length=128)


class RunRegistration(Model):
    goal: str = Field(default="", max_length=16000)
    engine_session_id: str = Field(min_length=1, max_length=256)
    engine_turn_id: str | None = Field(default=None, max_length=256)
    resumed_from_run_id: str | None = Field(default=None, max_length=128)
    task_id: str | None = Field(default=None, max_length=128)
    run_id: str | None = Field(default=None, min_length=1, max_length=128)
    local_manifest: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    discovered_skills: list[dict[str, Any]] = Field(default_factory=list, max_length=128)


class EventBatch(Model):
    events: list[TraceEventInput] = Field(default_factory=list, max_length=500)


class DeliveryAck(Model):
    stage: Literal["downloaded", "installed", "failed", "conflict"]
    release_id: str | None = Field(default=None, max_length=128)
    package_hash: str | None = Field(default=None, max_length=128)
    error: str | None = Field(default=None, max_length=4000)


class FeedbackSubmission(Model):
    verdict: Literal["accepted", "rejected", "corrected"]
    comment: str = Field(default="", max_length=4000)
    category: Literal["method", "transient", "permission", "preference", "other"] | None = None
    alternative: str | None = Field(default=None, max_length=4000)
    skill_id: str | None = Field(default=None, max_length=128)


class BindingCreate(Model):
    skill_id: str = Field(min_length=1, max_length=128)
    update_policy: Literal["follow", "fixed"] = "follow"
    target_release_id: str | None = Field(default=None, max_length=128)


class BindingUpdate(Model):
    revision: int = Field(ge=1)
    update_policy: Literal["follow", "fixed"]
    target_release_id: str | None = Field(default=None, max_length=128)


class SkillPolicyUpdate(Model):
    publication_policy: Literal["review", "auto_validated"] | None = None
    paused: bool | None = None
    revision: int | None = Field(default=None, ge=1)


class RollbackRequest(Model):
    release_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=4000)


class SkillImport(Model):
    files: list[dict[str, Any]] = Field(min_length=1, max_length=128)
    source: str = Field(default="", max_length=2048)


def require_owner(record_owner: str, owner: str, code: str = "NOT_FOUND") -> None:
    """统一的对象范围检查，跨用户访问与不存在返回同一错误。"""
    if record_owner != owner:
        raise TeamError(code, "对象不存在或当前用户无权访问", 404)
