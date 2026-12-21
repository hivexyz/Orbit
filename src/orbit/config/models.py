"""部署配置的数据模型与静态约束。"""

from typing import Any, Literal
from urllib.parse import urlparse

from jsonschema import Draft202012Validator
from pydantic import Field, field_validator, model_validator

from orbit.domain.harness import TurnLimits
from orbit.domain.models import Model


class RetryPolicy(Model):
    max_attempts: int = Field(default=1, ge=1, le=5)
    initial_delay_seconds: float = Field(default=0.2, ge=0.01, le=10)


class ToolConfig(Model):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    kind: Literal["cli", "mcp", "builtin"]
    description: str = Field(min_length=1)
    version: str = Field(default="1", min_length=1, max_length=128)
    permission: Literal["readonly", "writable"] = "readonly"
    idempotent: bool = False
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False}
    )
    timeout_seconds: float = Field(default=10, gt=0, le=300)
    output_max_bytes: int = Field(default=65536, ge=1024, le=4 * 1024 * 1024)
    retry: RetryPolicy = Field(default_factory=RetryPolicy)
    command: list[str] = Field(default_factory=list)
    arg_names: list[str] = Field(default_factory=list)
    path_args: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(default_factory=list)
    denied_paths: list[str] = Field(default_factory=list)
    workdir: str | None = None
    env_allowlist: list[str] = Field(default_factory=list)
    secret_env_keys: list[str] = Field(default_factory=list)
    network: Literal["inherit", "deny"] = "inherit"
    server_url: str | None = None
    tool_name: str | None = None
    bearer_token_env: str | None = None
    cache_ttl_seconds: float = Field(default=0, ge=0, le=86400)
    allow_repeated_results: bool = False

    @model_validator(mode="after")
    def check_contract(self) -> "ToolConfig":
        Draft202012Validator.check_schema(self.input_schema)
        if self.input_schema.get("type") != "object":
            raise ValueError("工具 schema 的顶层必须是 object")
        if self.permission == "writable" and self.retry.max_attempts > 1:
            raise ValueError("写工具禁止自动重试，避免重复副作用")
        if self.cache_ttl_seconds and (self.permission != "readonly" or not self.idempotent):
            raise ValueError("结果缓存仅适用于显式声明幂等的只读工具")
        if self.retry.max_attempts > 1 and not self.idempotent:
            raise ValueError("自动重试必须显式声明 idempotent=true")
        if self.network == "deny":
            # 本地子进程无法可靠封锁网络；拒绝伪装成已经生效的安全开关。
            raise ValueError("本地执行器不支持 network=deny，请使用外部隔离环境")
        if self.kind == "cli":
            if not self.command or not self.workdir:
                raise ValueError("CLI 必须配置固定 command 和 workdir")
            properties = self.input_schema.get("properties", {})
            if set(self.arg_names) != set(properties):
                raise ValueError("CLI arg_names 必须覆盖全部 schema 参数")
            if set(self.input_schema.get("required", [])) != set(self.arg_names):
                raise ValueError("CLI 位置参数必须全部必填，避免缺省造成参数错位")
            if self.input_schema.get("additionalProperties") is not False:
                raise ValueError("CLI schema 必须禁止未声明的参数")
            if not set(self.path_args).issubset(self.arg_names):
                raise ValueError("path_args 必须属于 arg_names")
            if self.path_args and not self.allowed_paths:
                raise ValueError("路径参数必须配置 allowed_paths")
            if len(set(self.arg_names)) != len(self.arg_names):
                raise ValueError("arg_names 不能重复")
        elif self.kind == "mcp":
            if not self.server_url or not self.tool_name:
                raise ValueError("MCP 必须配置 server_url 和 tool_name")
            parsed = urlparse(self.server_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("MCP 端点必须是合法 HTTP(S) URL")
            if parsed.username or parsed.password:
                raise ValueError("URL 中禁止包含凭据，使用 bearer_token_env")
        return self


class CredentialConfig(Model):
    name: str = Field(min_length=1)
    token_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]+$")
    allowed_tools: list[str] = Field(default_factory=lambda: ["*"])
    allow_writes: bool = False
    allowed_skills: list[str] = Field(default_factory=lambda: ["*"])
    manage_team: bool = False


class AuthConfig(Model):
    enabled: bool = False
    credentials: list[CredentialConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_credentials(self) -> "AuthConfig":
        if self.enabled and not self.credentials:
            raise ValueError("启用认证时必须配置 credentials")
        names = [item.name for item in self.credentials]
        if len(names) != len(set(names)):
            raise ValueError("调用方名称不能重复")
        return self


class PlannerConfig(Model):
    kind: Literal["rules", "openai"] = "rules"
    api: Literal["chat_completions", "responses"] = "chat_completions"
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str | None = "ORBIT_MODEL_API_KEY"
    model: str = "gpt-4o-mini"
    timeout_seconds: float = Field(default=30, gt=0, le=120)
    max_response_bytes: int = Field(default=262144, ge=1024, le=1048576)
    max_output_tokens: int = Field(default=1500, ge=64, le=32768)
    action_format: Literal["json", "miro_xml"] = "json"
    routes: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "version-brief": ["版本", "version"],
            "metric-brief": ["指标", "metric"],
        }
    )

    @field_validator("base_url")
    @classmethod
    def check_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("模型端点必须是合法 HTTP(S) URL")
        if parsed.username or parsed.password:
            raise ValueError("模型端点禁止包含凭据")
        return value.rstrip("/")


class BudgetConfig(Model):
    max_turns: int = Field(default=8, ge=1, le=300)
    max_model_calls: int = Field(default=9, ge=1, le=1000)
    max_tool_calls: int = Field(default=8, ge=1, le=1000)
    max_recovery_attempts: int = Field(default=4, ge=0, le=100)
    max_total_tokens: int = Field(default=100000, ge=1024, le=10000000)


class MemoryConfig(Model):
    keep_recent: int = Field(default=5, ge=1, le=50)
    max_context_tokens: int = Field(default=24576, ge=512, le=262144)
    observation_chars: int = Field(default=2048, ge=128, le=16000)
    max_evidence_entries: int = Field(default=128, ge=1, le=1000)
    max_completed_entries: int = Field(default=32, ge=1, le=300)
    max_report_bytes: int = Field(default=262144, ge=2048, le=1048576)


class RecoveryConfig(Model):
    max_no_progress_turns: int = Field(default=4, ge=1, le=50)
    initial_delay_seconds: float = Field(default=0.2, ge=0, le=10)


class SkillScriptBinding(Model):
    skill: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, max_length=2048)
    tool: str = Field(min_length=1)


class SkillsConfig(Model):
    directories: list[str] = Field(default_factory=lambda: ["../skills"])
    disabled: list[str] = Field(default_factory=list)
    strict_names: bool = True
    max_depth: int = Field(default=5, ge=1, le=10)
    max_directories: int = Field(default=2000, ge=1, le=10000)
    max_skills: int = Field(default=256, ge=1, le=2000)
    max_metadata_bytes: int = Field(default=32768, ge=1024, le=65536)
    max_file_bytes: int = Field(default=262144, ge=1024, le=1048576)
    max_resources: int = Field(default=2000, ge=1, le=10000)
    max_active: int = Field(default=4, ge=1, le=32)
    script_bindings: list[SkillScriptBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_bindings(self) -> "SkillsConfig":
        keys = [(entry.skill, entry.path) for entry in self.script_bindings]
        if len(keys) != len(set(keys)):
            raise ValueError("Skill 脚本绑定不能重复")
        return self


class TeamConfig(Model):
    """个人 Agent 团队初始化配置；远程部署可关闭默认员工预置。"""

    seed_defaults: bool = True


class LearningConfig(Model):
    """V2 集中学习、验证与分发的后台参数；与前台任务预算分开。"""

    engine: Literal["heuristic", "model"] = "heuristic"
    background_enabled: bool = True
    poll_interval_seconds: float = Field(default=0.5, ge=0.01, le=60)
    repeat_failure_threshold: int = Field(default=2, ge=1, le=100)
    max_traces_per_job: int = Field(default=8, ge=1, le=100)
    max_events_per_trace: int = Field(default=200, ge=1, le=2000)
    timeout_seconds: float = Field(default=60, gt=0, le=3600)
    # 外部 worker 领取任务后的租约超时；worker 定期心跳或上报进度续租。
    execution_lease_timeout_seconds: float = Field(default=120, gt=0, le=86400)
    gap_timeout_seconds: float = Field(default=3600, gt=0, le=86400 * 7)
    max_package_bytes: int = Field(default=4 * 1024 * 1024, ge=1024, le=16 * 1024 * 1024)
    max_delivery_attempts: int = Field(default=5, ge=1, le=100)
    policy_version: str = Field(default="1", min_length=1, max_length=64)


class RuntimeConfig(Model):
    database: str = "../var/orbit.sqlite3"
    concurrency: int = Field(default=4, ge=1, le=64)
    max_pending_tasks: int = Field(default=100, ge=1, le=10000)
    max_steps: int = Field(default=8, ge=1, le=32)
    budget: BudgetConfig | None = None
    harness_budget: TurnLimits = Field(default_factory=TurnLimits)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    task_timeout_seconds: float = Field(default=120, gt=0, le=3600)
    shutdown_grace_seconds: float = Field(default=10, ge=0, le=120)
    poll_interval_seconds: float = Field(default=0.2, ge=0.01, le=5)
    max_request_bytes: int = Field(default=65536, ge=1024, le=1048576)
    request_timeout_seconds: float = Field(default=10, gt=0, le=120)
    max_trace_events: int = Field(default=512, ge=32, le=10000)
    trace_payload_max_bytes: int = Field(default=65536, ge=1024, le=1048576)
    result_max_bytes: int = Field(default=1048576, ge=1024, le=4 * 1048576)
    retention_days: int = Field(default=30, ge=1, le=3650)
    maintenance_interval_seconds: float = Field(default=3600, ge=1, le=86400)

    def effective_budget(self) -> BudgetConfig:
        # 未提供新配置时沿用旧预算，已有部署无需立即修改 YAML。
        return self.budget or BudgetConfig(
            max_turns=self.max_steps,
            max_model_calls=self.max_steps + 1,
            max_tool_calls=self.max_steps,
        )
