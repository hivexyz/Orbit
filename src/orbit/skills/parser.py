"""完整 YAML frontmatter 解析，文件头和正文分阶段读取。"""

import hashlib
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from orbit.skills.models import SkillError, SkillMetadata


class UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in keys:
                    raise SkillError("SKILL_INVALID_YAML", "frontmatter 包含重复字段")
                keys.add(key)
            except TypeError as exc:
                raise SkillError("SKILL_INVALID_YAML", "frontmatter 字段名必须为标量") from exc
        return super().construct_mapping(node, deep=deep)


def read_frontmatter(path: Path, max_bytes: int = 32768) -> str:
    try:
        with path.open("rb") as stream:
            opening = stream.readline(max_bytes + 1)
            if opening.decode("utf-8-sig").rstrip(" \t\r\n") != "---":
                raise SkillError("SKILL_INVALID", "SKILL.md 必须以 YAML frontmatter 开始")
            chunks: list[bytes] = []
            size = len(opening)
            while line := stream.readline(max_bytes + 1):
                size += len(line)
                if size > max_bytes:
                    raise SkillError("SKILL_METADATA_LIMIT", "Skill 元数据超过大小上限")
                # 分隔符只能出现在行首，避免误切 YAML 多行文本中的 ---。
                if line.rstrip(b" \t\r\n") == b"---":
                    return b"".join(chunks).decode("utf-8")
                chunks.append(line)
    except (OSError, UnicodeError) as exc:
        raise SkillError("SKILL_READ_ERROR", "Skill 元数据不可读取或不是 UTF-8") from exc
    raise SkillError("SKILL_INVALID", "Skill 元数据缺少关闭分隔符")


def parse_metadata(header: str, directory_name: str, *, strict_names: bool = True) -> SkillMetadata:
    try:
        values = yaml.load(header, Loader=UniqueKeyLoader)
        if not isinstance(values, dict):
            raise SkillError("SKILL_INVALID", "Skill frontmatter 顶层必须为对象")
        metadata = SkillMetadata.model_validate(values)
    except (yaml.YAMLError, ValidationError, RecursionError) as exc:
        # 不回显 YAML 片段，诊断中可能存在尚未脱敏的配置内容。
        raise SkillError("SKILL_INVALID", "Skill 元数据不符合 Agent Skills 规范") from exc
    if strict_names and metadata.name != directory_name:
        raise SkillError("SKILL_NAME_MISMATCH", "Skill 名称必须与目录名一致")
    return metadata


def header_hash(header: str) -> str:
    return hashlib.sha256(header.encode()).hexdigest()


def read_instructions(
    path: Path, max_bytes: int, expected_header_hash: str | None = None
) -> tuple[str, str]:
    try:
        if path.stat().st_size > max_bytes:
            raise SkillError("SKILL_FILE_LIMIT", "SKILL.md 超过大小上限")
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise SkillError("SKILL_FILE_LIMIT", "SKILL.md 超过大小上限")
        lines = data.decode("utf-8-sig").splitlines(keepends=True)
    except (OSError, UnicodeError) as exc:
        raise SkillError("SKILL_READ_ERROR", "Skill 正文不可读取或不是 UTF-8") from exc
    closing = next(
        (index for index, line in enumerate(lines[1:], 1) if line.rstrip(" \t\r\n") == "---"), None
    )
    if closing is None:
        raise SkillError("SKILL_INVALID", "Skill 元数据缺少关闭分隔符")
    if (
        expected_header_hash is not None
        and header_hash("".join(lines[1:closing])) != expected_header_hash
    ):
        raise SkillError("SKILL_CHANGED", "激活时的 Skill 元数据与目录快照不同")
    return "".join(lines[closing + 1 :]).strip(), hashlib.sha256(data).hexdigest()
