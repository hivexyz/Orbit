"""Skill 候选、发布包与下载清单的不可变快照和整包校验。"""

import base64
import difflib
import hashlib
import re
import shutil
from pathlib import Path
from typing import Any

from orbit.config.settings import Settings
from orbit.domain.harness import identifier
from orbit.domain.learning import SkillRelease
from orbit.skills.catalog import SkillCatalog
from orbit.skills.models import SkillError
from orbit.skills.package import (
    collect_skill_files,
    compute_package_hash,
    file_sha256,
    manifest_from_files,
    package_hash_from_manifest,
    read_package_files,
    validate_relative_path,
)
from orbit.skills.parser import parse_metadata, read_frontmatter, read_instructions

_MARKDOWN_LINK = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def _namespace(owner: str) -> str:
    return hashlib.sha256(owner.encode()).hexdigest()[:24]


def _write_files(target: Path, files: list[tuple[str, bytes]]) -> None:
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    for relative, data in files:
        path = target / validate_relative_path(relative)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(data)
        path.chmod(0o600)


def _validate_files_size(files: list[tuple[str, bytes]], settings: Settings) -> None:
    max_file = settings.skills.max_file_bytes
    max_total = settings.learning.max_package_bytes
    total = 0
    for path, data in files:
        validate_relative_path(path)
        if len(data) > max_file:
            raise SkillError("SKILL_FILE_LIMIT", "Skill 包文件超过大小上限")
        total += len(data)
    if total > max_total:
        raise SkillError("SKILL_FILE_LIMIT", "Skill 包总大小超过上限")


def build_package(
    owner: str,
    files: list[tuple[str, bytes]],
    *,
    root: Path,
    settings: Settings,
    source: str = "",
) -> dict[str, Any]:
    """校验文件集合并写入不可变目录，返回包含整包哈希的元数据。"""
    if not files or not any(path == "SKILL.md" for path, _ in files):
        raise SkillError("SKILL_INVALID", "Skill 包必须包含 SKILL.md")
    if len(files) > 128:
        raise SkillError("SKILL_FILE_LIMIT", "Skill 目录最多包含 128 个文件")
    _validate_files_size(files, settings)
    manifest = manifest_from_files(files)
    package_hash = package_hash_from_manifest(manifest)
    parent = root / _namespace(owner) / identifier("pkg")
    staging = parent / "staging"
    final: Path | None = None
    try:
        _write_files(staging, files)
        header = read_frontmatter(staging / "SKILL.md", settings.skills.max_metadata_bytes)
        metadata = parse_metadata(header, "staging", strict_names=False)
        final = parent / metadata.name
        staging.rename(final)
        catalog = SkillCatalog(settings.skills.model_copy(update={"directories": [str(final)]}))
        catalog.discover()
        if len(catalog.list()) != 1 or catalog.diagnostics:
            raise SkillError("SKILL_INVALID", "Skill 目录或资源校验失败")
        _, content_hash = read_instructions(final / "SKILL.md", settings.skills.max_file_bytes)
        content = (final / "SKILL.md").read_text(encoding="utf-8")
        return {
            "name": metadata.name,
            "description": metadata.description,
            "source": source,
            "directory": str(final),
            "content": content,
            "content_hash": content_hash,
            "package_hash": package_hash,
            "resources": [path for path, _ in files if path != "SKILL.md"],
            "files": manifest,
        }
    except BaseException:
        if final is not None and final.exists():
            shutil.rmtree(final.parent, ignore_errors=True)
        else:
            shutil.rmtree(parent, ignore_errors=True)
        raise


def files_from_directory(
    source: Path,
    settings: Settings,
    *,
    content: str | None = None,
    file_overrides: dict[str, bytes] | None = None,
) -> list[tuple[str, bytes]]:
    entries = collect_skill_files(
        source,
        max_file_bytes=settings.skills.max_file_bytes,
        max_total_bytes=settings.learning.max_package_bytes,
        max_files=128,
    )
    files = {relative: path.read_bytes() for path, relative in entries}
    if content is not None:
        files["SKILL.md"] = content.encode("utf-8")
    for relative, data in (file_overrides or {}).items():
        files[validate_relative_path(relative)] = data
    return sorted(files.items())


def snapshot_package(
    owner: str,
    source: Path,
    *,
    root: Path,
    settings: Settings,
    content: str | None = None,
    file_overrides: dict[str, bytes] | None = None,
) -> dict[str, Any]:
    files = files_from_directory(source, settings, content=content, file_overrides=file_overrides)
    return build_package(owner, files, root=root, settings=settings, source=str(source))


def release_files(release: SkillRelease, settings: Settings) -> list[tuple[str, bytes]]:
    """从不可变发布目录读取文件，并核对发布时记录的整包哈希。"""
    directory = Path(release.package_dir)
    if not directory.is_dir():
        raise SkillError("SKILL_PACKAGE_MISSING", "发布包目录不可读取")
    files = read_package_files(
        directory,
        max_file_bytes=settings.skills.max_file_bytes,
        max_total_bytes=settings.learning.max_package_bytes,
        max_files=128,
    )
    actual = package_hash_from_manifest(manifest_from_files(files))
    if actual != release.package_hash:
        raise SkillError("SKILL_PACKAGE_HASH_MISMATCH", "发布包内容与记录哈希不一致")
    return files


def package_for_download(release: SkillRelease, settings: Settings) -> dict[str, Any]:
    files = release_files(release, settings)
    manifest = manifest_from_files(files)
    by_path = dict(files)
    return {
        "release_id": release.id,
        "skill_id": release.skill_id,
        "version": release.version,
        "package_hash": release.package_hash,
        "content_hash": release.content_hash,
        "files": [
            {
                "path": item["path"],
                "sha256": item["sha256"],
                "size": item["size"],
                "encoding": "base64",
                "content": base64.b64encode(by_path[item["path"]]).decode("ascii"),
            }
            for item in manifest
        ],
    }


def package_from_upload(
    owner: str,
    files: list[dict[str, Any]],
    *,
    root: Path,
    settings: Settings,
    source: str = "",
) -> dict[str, Any]:
    from orbit.skills.package import decode_package_files

    decoded = decode_package_files(
        files,
        max_file_bytes=settings.skills.max_file_bytes,
        max_total_bytes=settings.learning.max_package_bytes,
        max_files=128,
    )
    return build_package(owner, decoded, root=root, settings=settings, source=source)


def apply_edit(content: str, edit: dict[str, Any]) -> str:
    """把结构化修订应用到当前 Skill 正文，便于基础版本变化时重新合并。"""
    kind = edit.get("kind", "append_section")
    if kind == "append_section":
        heading = str(edit.get("heading") or "## 经验修订").strip()
        bullets = [str(item).strip() for item in edit.get("bullets", []) if str(item).strip()]
        if not heading or not bullets:
            raise ValueError("修订缺少标题或内容")
        lines = content.rstrip().splitlines()
        if heading in lines:
            index = lines.index(heading) + 1
            existing = set(lines)
            new_lines = [line for line in bullets if line not in existing]
            lines[index:index] = new_lines
            return "\n".join(lines).rstrip() + "\n"
        section = [
            heading,
            *[f"- {bullet}" if not bullet.startswith("- ") else bullet for bullet in bullets],
        ]
        return "\n".join([*lines, "", *section]).rstrip() + "\n"
    if kind == "append_text":
        text = str(edit.get("text") or "").strip()
        if not text:
            raise ValueError("修订内容为空")
        if text in content:
            return content
        return content.rstrip() + "\n\n" + text + "\n"
    raise ValueError(f"不支持的修订类型：{kind}")


def unified_diff(base_content: str, proposed_content: str, skill_name: str) -> str:
    return "".join(
        difflib.unified_diff(
            base_content.splitlines(keepends=True),
            proposed_content.splitlines(keepends=True),
            fromfile=f"{skill_name}@base",
            tofile=f"{skill_name}@candidate",
        )
    )


def validate_links(content: str, file_paths: set[str]) -> list[str]:
    """检查 Markdown 中的相对资源链接，忽略外部地址与页内锚点。"""
    errors: list[str] = []
    for match in _MARKDOWN_LINK.finditer(content):
        target = match.group(1).strip().strip("<>").split()[0] if match.group(1).strip() else ""
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        path = target.split("#", 1)[0]
        if not path:
            continue
        try:
            normalized = validate_relative_path(path.lstrip("./"))
        except SkillError:
            errors.append(f"链接路径越界：{target}")
            continue
        if normalized not in file_paths:
            errors.append(f"链接目标不存在：{target}")
    return errors


def files_manifest_hash(files: list[tuple[str, bytes]]) -> str:
    return compute_package_hash([(path, file_sha256(data)) for path, data in files])
