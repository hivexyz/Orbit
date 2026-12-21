"""配置加载与路径解析，执行过程只读取已加载的设置。"""

import os
import sys
from pathlib import Path

import yaml
from pydantic import Field, PrivateAttr, model_validator

from orbit.config.environment import load_dotenv_file, model_env_settings
from orbit.config.models import (
    AuthConfig,
    LearningConfig,
    PlannerConfig,
    RuntimeConfig,
    SkillsConfig,
    TeamConfig,
    ToolConfig,
)
from orbit.domain.harness import HARNESS_TOOL_NAMES
from orbit.domain.models import Model


class Settings(Model):
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    planner: PlannerConfig = Field(default_factory=PlannerConfig)
    tools: list[ToolConfig] = Field(default_factory=list)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    team: TeamConfig = Field(default_factory=TeamConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    _config_dir: Path = PrivateAttr(default_factory=Path.cwd)

    @model_validator(mode="after")
    def check_names(self) -> "Settings":
        names = [tool.name for tool in self.tools]
        if len(names) != len(set(names)):
            raise ValueError("工具名称不能重复")
        if set(names) & HARNESS_TOOL_NAMES:
            raise ValueError("工具名称与内置 Skill 操作冲突")
        for credential in self.auth.credentials:
            unknown = set(credential.allowed_tools) - set(names) - {"*", "metric_summary"}
            if unknown:
                raise ValueError(f"调用方引用了不存在的工具：{sorted(unknown)}")
        return self

    @classmethod
    def load(cls, path: str | Path, *, env_file: str | Path | None = Path(".env")) -> "Settings":
        if env_file is not None:
            load_dotenv_file(env_file)
        source = Path(path).resolve(strict=True)
        if source.stat().st_size > 1024 * 1024:
            raise ValueError("配置文件不能超过 1 MiB")
        raw = yaml.safe_load(source.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("配置文件顶层必须是对象")
        env_model = model_env_settings()
        if env_model:
            planner = raw.get("planner")
            if planner is None and "planner" not in raw:
                planner = {}
            if isinstance(planner, dict):
                raw["planner"] = {**env_model, **planner}
        settings = cls.model_validate(raw)
        settings._config_dir = source.parent
        settings.runtime.database = str(settings.resolve_path(settings.runtime.database))
        settings.skills.directories = [
            str((settings._config_dir / Path(path).expanduser()).resolve())
            for path in settings.skills.directories
        ]
        for tool in settings.tools:
            if tool.kind == "cli":
                tool.workdir = str(settings.resolve_path(tool.workdir or "."))
                executable = tool.command[0]
                if executable == "${PYTHON}":
                    tool.command[0] = sys.executable
                elif not Path(executable).is_absolute():
                    raise ValueError("可执行文件必须使用绝对路径或 ${PYTHON}")
                if not Path(tool.command[0]).is_file() or not os.access(tool.command[0], os.X_OK):
                    raise ValueError(f"工具 {tool.name} 的可执行文件不可用")
                if os.name == "nt" and Path(tool.command[0]).suffix.lower() in {".bat", ".cmd"}:
                    raise ValueError(
                        "Windows CLI 请配置 exe 和明确脚本参数，批处理会隐式使用 shell"
                    )
                if not Path(tool.workdir).is_dir():
                    raise ValueError(f"工具 {tool.name} 的 workdir 不存在")
                tool.allowed_paths = [str(settings.resolve_path(p)) for p in tool.allowed_paths]
                tool.denied_paths = [str(settings.resolve_path(p)) for p in tool.denied_paths]
        return settings

    def resolve_path(self, value: str) -> Path:
        return (self._config_dir / value).resolve()
