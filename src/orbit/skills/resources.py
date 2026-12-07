"""Skill 资源只允许在所属目录内读取，脚本执行另走已注册工具。"""

import base64
import hashlib
import mimetypes
import os
from pathlib import Path
from typing import Any

from orbit.skills.models import SkillError

SKIPPED_DIRECTORIES = {".git", "node_modules", "__pycache__", ".venv"}


def _resource_bytes(root: Path, relative: str, max_bytes: int) -> bytes:
    path = resolve_resource(root, relative)
    try:
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
    except OSError as exc:
        raise SkillError("SKILL_RESOURCE_NOT_FOUND", "资源读取失败") from exc
    if len(data) > max_bytes:
        raise SkillError("SKILL_RESOURCE_LIMIT", "资源超过版本校验的大小上限")
    return data


def resource_digest(root: Path, relative: str, max_bytes: int) -> str:
    return hashlib.sha256(_resource_bytes(root, relative, max_bytes)).hexdigest()


def resource_inventory(
    root: Path,
    resources: list[str],
    max_file_bytes: int,
    max_total_bytes: int = 8 * 1024 * 1024,
) -> dict[str, str]:
    inventory: dict[str, str] = {}
    total = 0
    for relative in resources:
        data = _resource_bytes(root, relative, max_file_bytes)
        total += len(data)
        if total > max_total_bytes:
            raise SkillError("SKILL_RESOURCE_LIMIT", "Skill 资源总量超过版本校验预算")
        inventory[relative] = hashlib.sha256(data).hexdigest()
    return inventory


def bounded_children(directory: Path, limit: int) -> list[Path]:
    children: list[Path] = []
    with os.scandir(directory) as entries:
        for entry in entries:
            if len(children) >= limit:
                raise SkillError("SKILL_SCAN_LIMIT", "单个目录的条目数量超过扫描上限")
            children.append(directory / entry.name)
    return sorted(children, key=lambda path: path.name)


def resolve_resource(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts or not relative or "\x00" in relative:
        raise SkillError("SKILL_PATH_DENIED", "资源路径必须相对于 Skill 目录")
    path = (root / candidate).resolve()
    if root.resolve() != root or not path.is_relative_to(root):
        raise SkillError("SKILL_PATH_DENIED", "资源路径超出所属 Skill 的范围")
    if path.name == ".env" or any(part in SKIPPED_DIRECTORIES for part in candidate.parts):
        raise SkillError("SKILL_PATH_DENIED", "该资源不允许通过 Skill 读取")
    if not path.is_file():
        raise SkillError("SKILL_RESOURCE_NOT_FOUND", "Skill 中没有这个文件")
    return path


def list_resources(root: Path, max_files: int = 2000, max_depth: int = 5) -> list[str]:
    files: list[str] = []
    pending = [(root, 0)]
    visited = 0
    while pending and len(files) < max_files and visited < max_files:
        directory, depth = pending.pop()
        visited += 1
        try:
            children = bounded_children(directory, max_files)
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or child.name in SKIPPED_DIRECTORIES or child.name == ".env":
                continue
            if child.is_dir() and depth < max_depth:
                pending.append((child, depth + 1))
            elif child.is_file() and child.name != "SKILL.md":
                files.append(child.relative_to(root).as_posix())
                if len(files) >= max_files:
                    break
    return sorted(files)


def read_resource(
    root: Path, relative: str, max_bytes: int, *, offset: int = 0, limit: int = 4096
) -> dict[str, Any]:
    if offset < 0 or not 1 <= limit <= 16384:
        raise SkillError("INVALID_ARGUMENTS", "Skill 资源分页参数不合法")
    path = resolve_resource(root, relative)
    if path.stat().st_size > max_bytes:
        raise SkillError("SKILL_RESOURCE_LIMIT", "Skill 资源超过大小上限")
    try:
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
    except OSError as exc:
        raise SkillError("SKILL_RESOURCE_NOT_FOUND", "Skill 资源读取失败") from exc
    if len(data) > max_bytes:
        raise SkillError("SKILL_RESOURCE_LIMIT", "Skill 资源超过大小上限")
    try:
        text = data.decode("utf-8")
        encoding = "utf-8"
    except UnicodeError:
        text = base64.b64encode(data).decode("ascii")
        encoding = "base64"
    return {
        "path": relative,
        "encoding": encoding,
        "media_type": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
        "content": text[offset : offset + limit],
        "total_chars": len(text),
        "next_offset": offset + limit if offset + limit < len(text) else None,
    }
