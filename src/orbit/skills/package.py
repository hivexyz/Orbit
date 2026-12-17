"""Skill 包的共享路径边界、整包哈希与清单校验。

服务端发布包与接入组件下载校验使用同一套算法，避免两边哈希口径不一致。
"""

import base64
import hashlib
import os
import stat
from pathlib import Path
from typing import Any

from orbit.skills.models import SkillError

SKIPPED_DIRECTORIES = frozenset({".git", "node_modules", "__pycache__"})
DEFAULT_MAX_FILE_BYTES = 262144
DEFAULT_MAX_TOTAL_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_FILES = 128


def validate_relative_path(path: str) -> str:
    """只接受包内相对 POSIX 路径，拒绝绝对路径、穿越和特殊字符。"""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise SkillError("SKILL_PATH_DENIED", "Skill 包路径为空或包含非法字符")
    if "\\" in path or path.startswith("/") or (len(path) > 1 and path[1] == ":"):
        raise SkillError("SKILL_PATH_DENIED", "Skill 包必须使用相对 POSIX 路径")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise SkillError("SKILL_PATH_DENIED", "Skill 包路径不能包含空段、. 或 ..")
    if any(len(part.encode("utf-8")) > 255 for part in parts):
        raise SkillError("SKILL_PATH_DENIED", "Skill 包路径段过长")
    return path


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_package_hash(entries: list[tuple[str, str]]) -> str:
    """entries 为 (相对路径, 文件 sha256)，按路径排序后计算整包哈希。"""
    normalized: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path, digest in entries:
        validate_relative_path(path)
        if path in seen:
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包包含重复路径")
        seen.add(path)
        normalized.append((path, digest))
    payload = "".join(
        f"{path}\0{digest}\n" for path, digest in sorted(normalized, key=lambda item: item[0])
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def collect_skill_files(
    source: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
) -> list[tuple[Path, str]]:
    """收集 Skill 目录内普通文件；符号链接和特殊文件直接拒绝。"""
    if source.is_symlink():
        raise SkillError("SKILL_PATH_DENIED", "Skill 目录不能是符号链接")
    source = source.expanduser().resolve(strict=True)
    if not source.is_dir():
        raise SkillError("SKILL_PATH_DENIED", "请选择包含 SKILL.md 的目录")
    files: list[tuple[Path, str]] = []
    total = 0
    for directory, dirs, names in os.walk(source, followlinks=False):
        base = Path(directory)
        for name in dirs:
            if (base / name).is_symlink():
                raise SkillError("SKILL_PATH_DENIED", "Skill 不能包含符号链接目录")
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRECTORIES)
        for name in sorted(names):
            file = base / name
            if file.is_symlink() or not file.is_file():
                raise SkillError("SKILL_PATH_DENIED", "Skill 不能包含符号链接或特殊文件")
            relative = validate_relative_path(file.relative_to(source).as_posix())
            size = file.stat().st_size
            total += size
            if size > max_file_bytes or total > max_total_bytes:
                raise SkillError("SKILL_FILE_LIMIT", "Skill 文件或目录超过大小上限")
            files.append((file, relative))
            if len(files) > max_files:
                raise SkillError("SKILL_FILE_LIMIT", f"Skill 目录最多包含 {max_files} 个文件")
    files.sort(key=lambda item: item[1])
    return files


def read_package_files(
    source: Path,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
) -> list[tuple[str, bytes]]:
    result: list[tuple[str, bytes]] = []
    for path, relative in collect_skill_files(
        source,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
        max_files=max_files,
    ):
        result.append((relative, path.read_bytes()))
    return result


def manifest_from_files(files: list[tuple[str, bytes]]) -> list[dict[str, Any]]:
    manifest: list[dict[str, Any]] = []
    seen: set[str] = set()
    for relative, data in sorted(files, key=lambda item: item[0]):
        validate_relative_path(relative)
        if relative in seen:
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包包含重复路径")
        seen.add(relative)
        manifest.append({"path": relative, "sha256": file_sha256(data), "size": len(data)})
    return manifest


def package_hash_from_manifest(manifest: list[dict[str, Any]]) -> str:
    entries: list[tuple[str, str]] = []
    for item in manifest:
        if not isinstance(item, dict):
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包清单条目格式无效")
        path = item.get("path")
        digest = item.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str):
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包清单缺少路径或哈希")
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包哈希格式无效")
        entries.append((path, digest))
    return compute_package_hash(entries)


def decode_package_files(
    files: list[dict[str, Any]],
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    expected_hash: str | None = None,
) -> list[tuple[str, bytes]]:
    """校验并解码下载/上传的包文件清单，返回 (路径, 内容)。"""
    if not isinstance(files, list) or not files:
        raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包为空")
    if len(files) > max_files:
        raise SkillError("SKILL_FILE_LIMIT", f"Skill 包最多包含 {max_files} 个文件")
    decoded: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    total = 0
    for item in files:
        if not isinstance(item, dict):
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包条目格式无效")
        path = validate_relative_path(item.get("path", ""))
        if path in seen:
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包包含重复路径")
        seen.add(path)
        content = item.get("content")
        encoding = item.get("encoding", "base64")
        if not isinstance(content, str):
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包文件内容缺失")
        try:
            data = (
                base64.b64decode(content, validate=True)
                if encoding == "base64"
                else content.encode("utf-8")
            )
        except (ValueError, TypeError) as exc:
            raise SkillError("SKILL_PACKAGE_INVALID", "Skill 包文件编码无效") from exc
        if len(data) > max_file_bytes:
            raise SkillError("SKILL_FILE_LIMIT", "Skill 包文件超过大小上限")
        total += len(data)
        if total > max_total_bytes:
            raise SkillError("SKILL_FILE_LIMIT", "Skill 包总大小超过上限")
        expected_digest = item.get("sha256")
        if expected_digest is not None and expected_digest != file_sha256(data):
            raise SkillError("SKILL_PACKAGE_HASH_MISMATCH", "Skill 包文件哈希不匹配")
        decoded.append((path, data))
    manifest = manifest_from_files(decoded)
    actual_hash = package_hash_from_manifest(manifest)
    if expected_hash is not None and actual_hash != expected_hash:
        raise SkillError("SKILL_PACKAGE_HASH_MISMATCH", "Skill 整包哈希不匹配")
    decoded.sort(key=lambda item: item[0])
    return decoded


def write_package_files(target: Path, files: list[tuple[str, bytes]]) -> None:
    """把已校验的文件写入目标目录；调用方负责目录的原子创建与清理。"""
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    for relative, data in files:
        path = target / validate_relative_path(relative)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(data)
        path.chmod(0o600)
    if target.is_symlink() or any(
        item.is_symlink() or not item.is_file()
        for item in target.rglob("*")
        if item.is_file() or item.is_symlink()
    ):
        raise SkillError("SKILL_PATH_DENIED", "Skill 包写入后包含非法文件")
    if not stat.S_ISDIR(target.stat().st_mode):
        raise SkillError("SKILL_PATH_DENIED", "Skill 包目标不是目录")
