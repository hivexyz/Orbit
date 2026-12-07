"""Agent Skills 的文档契约；元数据用于发现，正文在激活后才加载。"""

from pathlib import Path
from typing import Any

from pydantic import ConfigDict, Field, field_validator

from orbit.domain.models import Model


class SkillError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SkillMetadata(Model):
    model_config = ConfigDict(extra="ignore", populate_by_name=True, frozen=True)
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    description: str = Field(min_length=1, max_length=1024)
    license: str | None = None
    compatibility: str | None = Field(default=None, min_length=1, max_length=500)
    metadata: dict[str, str] = Field(default_factory=dict, strict=True)
    allowed_tools: str | None = Field(default=None, alias="allowed-tools")
    disable_model_invocation: bool = Field(default=False, alias="disable-model-invocation")
    user_invocable: bool = Field(default=True, alias="user-invocable")

    @field_validator("description")
    @classmethod
    def nonblank_description(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("description 不能为空白")
        return value.strip()


class SkillDefinition(Model):
    metadata: SkillMetadata
    root: Path
    location: Path
    header_hash: str
    source_type: str = "agentskills"

    @property
    def name(self) -> str:
        return self.metadata.name

    @property
    def description(self) -> str:
        return self.metadata.description

    def disclosure(self) -> dict[str, str]:
        # 第一层只披露名称和描述，不把文件正文或宿主绝对路径送给模型。
        return {"name": self.name, "description": self.description}


class ActiveSkill(Model):
    name: str
    description: str
    instructions: str
    content_hash: str
    resources: list[str] = Field(default_factory=list)
    allowed_tools: str | None = None
    compatibility: str | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    license: str | None = None

    def model_context(self) -> dict[str, Any]:
        value = self.model_dump(mode="json")
        value["metadata"] = {
            key: item for key, item in self.metadata.items() if key in {"version", "author"}
        }
        resources = []
        size = 0
        for resource in self.resources[:64]:
            size += len(resource)
            if size > 2048:
                break
            resources.append(resource)
        value["resources"] = resources
        value["resource_count"] = len(self.resources)
        value["resources_truncated"] = len(resources) < len(self.resources)
        return value


class SkillDiagnostic(Model):
    code: str
    location: str
    message: str
