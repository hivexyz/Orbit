"""配置目录内的有界发现；第一条目录优先，冲突和错误进入诊断。"""

import json
from pathlib import Path

from orbit.config.models import SkillsConfig
from orbit.skills.models import ActiveSkill, SkillDefinition, SkillDiagnostic, SkillError
from orbit.skills.parser import header_hash, parse_metadata, read_frontmatter, read_instructions
from orbit.skills.resources import SKIPPED_DIRECTORIES, bounded_children, list_resources


class SkillCatalog:
    def __init__(self, config: SkillsConfig | None = None) -> None:
        self.config = config or SkillsConfig(directories=[])
        self._skills: dict[str, SkillDefinition] = {}
        self._visited: set[Path] = set()
        self.diagnostics: list[SkillDiagnostic] = []

    def get(self, name: str) -> SkillDefinition:
        try:
            return self._skills[name].model_copy(deep=True)
        except KeyError as exc:
            raise SkillError("UNKNOWN_SKILL", "Skill 未被发现或已禁用") from exc

    def list(self) -> list[SkillDefinition]:
        return [self.get(name) for name in sorted(self._skills)]

    def discover(self) -> None:
        self._skills.clear()
        self.diagnostics.clear()
        self._visited.clear()
        for configured in self.config.directories:
            root = Path(configured).resolve()
            if not root.is_dir():
                self._diagnostic("SKILL_DIRECTORY_MISSING", root, "配置的 Skill 目录不存在")
                continue
            pending = [(root, 0)]
            while pending:
                directory, depth = pending.pop()
                if directory in self._visited:
                    continue
                if not self._visit(directory):
                    return
                standard = directory / "SKILL.md"
                plugin = directory / ".claude-plugin/SKILL.md"
                manifest = directory / ".claude-plugin/marketplace.json"
                if manifest.is_file():
                    self._marketplace(root, directory, manifest)
                elif plugin.is_file():
                    self._register(root, directory, plugin, "claude-plugin")
                elif standard.is_file():
                    self._register(root, directory, standard, "agentskills")
                else:
                    try:
                        children = list(
                            reversed(bounded_children(directory, self.config.max_directories))
                        )
                    except (OSError, SkillError) as exc:
                        if isinstance(exc, SkillError):
                            self._diagnostic(exc.code, directory, str(exc))
                        continue
                    pending.extend(
                        (child, depth + 1)
                        for child in children
                        if child.is_dir()
                        and not child.is_symlink()
                        and child.name not in SKIPPED_DIRECTORIES
                        and depth < self.config.max_depth
                    )

    def _diagnostic(self, code: str, path: Path, message: str) -> None:
        self.diagnostics.append(SkillDiagnostic(code=code, location=str(path), message=message))

    def _visit(self, directory: Path) -> bool:
        if directory in self._visited:
            return True
        if len(self._visited) >= self.config.max_directories:
            self._diagnostic("SKILL_SCAN_LIMIT", directory, "目录扫描达到上限")
            return False
        self._visited.add(directory)
        return True

    def _register(
        self, configured_root: Path, root: Path, location: Path, source_type: str
    ) -> None:
        try:
            location = location.resolve()
            root = root.resolve()
            if (
                not location.is_relative_to(configured_root)
                or not root.is_relative_to(configured_root)
                or not location.is_relative_to(root)
            ):
                raise SkillError("SKILL_PATH_DENIED", "Skill 文件超出配置目录")
            if location.stat().st_size > self.config.max_file_bytes:
                raise SkillError("SKILL_FILE_LIMIT", "SKILL.md 超过大小上限")
            header = read_frontmatter(location, self.config.max_metadata_bytes)
            metadata = parse_metadata(header, root.name, strict_names=self.config.strict_names)
            if metadata.name != root.name:
                self._diagnostic(
                    "SKILL_NAME_MISMATCH", location, "兼容模式加载了目录名不同的 Skill"
                )
            if metadata.name in self.config.disabled:
                return
            if metadata.name in self._skills:
                self._diagnostic("SKILL_SHADOWED", location, "同名 Skill 已由更高优先级目录提供")
                return
            if len(self._skills) >= self.config.max_skills:
                raise SkillError("SKILL_SCAN_LIMIT", "发现的 Skill 数量达到上限")
            self._skills[metadata.name] = SkillDefinition(
                metadata=metadata,
                root=root,
                location=location,
                header_hash=header_hash(header),
                source_type=source_type,
            )
        except (SkillError, OSError) as exc:
            self._diagnostic(
                exc.code if isinstance(exc, SkillError) else "SKILL_READ_ERROR",
                location,
                str(exc) if isinstance(exc, SkillError) else "Skill 文件读取失败",
            )

    def _marketplace(self, configured_root: Path, root: Path, manifest: Path) -> None:
        try:
            if not manifest.resolve().is_relative_to(configured_root):
                raise SkillError("SKILL_PATH_DENIED", "Marketplace 文件超出配置目录")
            if manifest.stat().st_size > self.config.max_file_bytes:
                raise SkillError("SKILL_FILE_LIMIT", "Marketplace 文件超过大小上限")
            data = json.loads(manifest.read_text(encoding="utf-8"))
            plugins = data.get("plugins", [])
            if not isinstance(plugins, list) or any(
                not isinstance(plugin, dict) for plugin in plugins
            ):
                raise SkillError("SKILL_INVALID_MARKETPLACE", "plugins 必须为对象数组")
            for plugin in plugins:
                source = plugin.get("source", ".")
                if not isinstance(source, str) or source.startswith(("https:", "http:", "git:")):
                    self._diagnostic(
                        "SKILL_REMOTE_SOURCE_UNSUPPORTED", manifest, "只加载本地 Skill 包"
                    )
                    continue
                base = (root / source).resolve()
                if not base.is_relative_to(root):
                    raise SkillError("SKILL_PATH_DENIED", "Marketplace source 超出仓库范围")
                references = plugin.get("skills")
                if references is not None and (
                    not isinstance(references, list)
                    or any(not isinstance(reference, str) for reference in references)
                ):
                    raise SkillError("SKILL_INVALID_MARKETPLACE", "skills 必须为路径字符串数组")
                if references is None:
                    folder = base / "skills"
                    if folder.is_dir() and not self._visit(folder):
                        return
                    references = (
                        [
                            path.relative_to(base).as_posix()
                            for path in bounded_children(folder, self.config.max_directories)
                            if path.is_dir()
                        ]
                        if folder.is_dir()
                        else ["."]
                    )
                for reference in references:
                    target = (base / reference).resolve()
                    if not target.is_relative_to(root):
                        raise SkillError("SKILL_PATH_DENIED", "Marketplace 引用超出仓库范围")
                    location = target if target.name == "SKILL.md" else target / "SKILL.md"
                    if location.is_file():
                        if not self._visit(location.parent):
                            return
                        self._register(
                            configured_root, location.parent, location, "claude-marketplace"
                        )
        except (ValueError, TypeError, AttributeError, OSError) as exc:
            self._diagnostic(
                exc.code if isinstance(exc, SkillError) else "SKILL_INVALID_MARKETPLACE",
                manifest,
                str(exc) if isinstance(exc, SkillError) else "Marketplace 格式无效",
            )

    def activate(self, name: str) -> ActiveSkill:
        skill = self.get(name)
        if not skill.location.resolve().is_relative_to(skill.root):
            raise SkillError("SKILL_PATH_DENIED", "Skill 文件路径已发生越界变化")
        header = read_frontmatter(skill.location, self.config.max_metadata_bytes)
        if header_hash(header) != skill.header_hash:
            raise SkillError("SKILL_CHANGED", "Skill 元数据已变化，请重新发现目录")
        instructions, digest = read_instructions(
            skill.location, self.config.max_file_bytes, skill.header_hash
        )
        return ActiveSkill(
            name=name,
            description=skill.description,
            instructions=instructions,
            content_hash=digest,
            allowed_tools=skill.metadata.allowed_tools,
            compatibility=skill.metadata.compatibility,
            metadata=skill.metadata.metadata,
            license=skill.metadata.license,
            resources=list_resources(skill.root, self.config.max_resources, self.config.max_depth),
        )
