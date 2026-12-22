"""管理用户的能力资产；正文、工具定义与 Agent 绑定都按版本保存。"""

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from orbit.config.environment import environment_value
from orbit.config.models import SkillsConfig
from orbit.config.settings import Settings
from orbit.domain.harness import digest, identifier
from orbit.domain.team import (
    AssetKind,
    AssetRecord,
    EmployeeConfig,
    McpRegistration,
    McpToolPolicy,
    SkillEdit,
    TeamError,
)
from orbit.skills.catalog import SkillCatalog
from orbit.skills.parser import parse_metadata, read_frontmatter, read_instructions
from orbit.storage.team import TeamStore
from orbit.tools.base import ToolRegistry
from orbit.tools.mcp import BoundedTransport, ResponseBudget


def mcp_tool_name(connection_id: str, tool_name: str) -> str:
    """用连接身份消除远端同名工具冲突，模型拿不到连接地址和认证配置。"""
    return "mcp_" + digest([connection_id, tool_name])[:24]


class TeamAssets:
    def __init__(self, store: TeamStore, settings: Settings, registry: ToolRegistry) -> None:
        self.store, self.settings, self.registry = store, settings, registry
        self.root = Path(settings.runtime.database + ".team").resolve()
        self._mutation = asyncio.Lock()

    def _snapshot_skill(
        self,
        owner: str,
        source: Path,
        content: str | None = None,
        *,
        source_label: str | None = None,
    ) -> dict[str, Any]:
        if source.is_symlink():
            raise TeamError("SKILL_PATH_DENIED", "Skill 目录不能是符号链接")
        source = source.expanduser().resolve(strict=True)
        if not source.is_dir():
            raise TeamError("SKILL_PATH_DENIED", "请选择包含 SKILL.md 的目录")
        files: list[tuple[Path, Path]] = []
        total = 0
        for directory, dirs, names in os.walk(source, followlinks=False):
            base = Path(directory)
            for name in dirs:
                if (base / name).is_symlink():
                    raise TeamError("SKILL_PATH_DENIED", "Skill 不能包含符号链接目录")
            dirs[:] = [d for d in dirs if d not in {".git", "node_modules", "__pycache__"}]
            for name in names:
                file = base / name
                if file.is_symlink() or not file.is_file():
                    raise TeamError("SKILL_PATH_DENIED", "Skill 不能包含符号链接或特殊文件")
                size = file.stat().st_size
                total += size
                if size > self.settings.skills.max_file_bytes or total > 4 * 1024 * 1024:
                    raise TeamError("SKILL_FILE_LIMIT", "Skill 文件或目录超过大小上限")
                files.append((file, file.relative_to(source)))
                if len(files) > 128:
                    raise TeamError("SKILL_FILE_LIMIT", "Skill 目录最多包含 128 个文件")
        header = read_frontmatter(source / "SKILL.md")
        metadata = parse_metadata(header, source.name)
        namespace = hashlib.sha256(owner.encode()).hexdigest()[:24]
        target = self.root / namespace / identifier("snapshot") / metadata.name
        target.mkdir(parents=True, mode=0o700)
        try:
            for original, relative in files:
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                # 复制到不可变版本后再使用；注册本身不执行脚本。
                shutil.copyfile(original, destination, follow_symlinks=False)
                destination.chmod(0o600)
            if content is not None:
                if len(content.encode()) > self.settings.skills.max_file_bytes:
                    raise TeamError("SKILL_FILE_LIMIT", "Skill 正文超过大小上限")
                (target / "SKILL.md").write_text(content, encoding="utf-8")
            header = read_frontmatter(target / "SKILL.md")
            metadata = parse_metadata(header, source.name)
            _, content_hash = read_instructions(
                target / "SKILL.md", self.settings.skills.max_file_bytes
            )
            catalog = SkillCatalog(SkillsConfig(directories=[str(target)]))
            catalog.discover()
            if len(catalog.list()) != 1 or catalog.diagnostics:
                raise TeamError("SKILL_INVALID", "Skill 目录或资源校验失败")
            return {
                "name": metadata.name,
                "description": metadata.description,
                "source": source_label or str(source),
                "directory": str(target),
                "content": (target / "SKILL.md").read_text(encoding="utf-8"),
                "content_hash": content_hash,
                "resources": [
                    str(relative) for _, relative in files if str(relative) != "SKILL.md"
                ],
            }
        except BaseException:
            # 仅清理本次尚未发布的目录；历史版本保留供在途任务使用。
            shutil.rmtree(target.parent)
            raise

    @staticmethod
    def _normalize_upload_files(
        files: list[tuple[str, bytes]],
    ) -> list[tuple[PurePosixPath, bytes]]:
        normalized: list[tuple[PurePosixPath, bytes]] = []
        for raw_name, content in files:
            name = str(raw_name or "").replace("\\", "/")
            if not name or "\x00" in name:
                raise TeamError("SKILL_PATH_DENIED", "Skill 文件名无效")
            path = PurePosixPath(name)
            if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
                raise TeamError("SKILL_PATH_DENIED", "Skill 文件路径无效")
            if path.name == ".DS_Store" or "__MACOSX" in path.parts:
                continue
            if any(part in {".git", "node_modules", "__pycache__"} for part in path.parts):
                continue
            normalized.append((path, content))
        if not normalized:
            raise TeamError("SKILL_INVALID", "请选择包含 SKILL.md 的 Skill 文件夹")
        # 浏览器选择文件夹时通常包含顶层目录名；所有文件共享同一顶层时剥离。
        if all(len(path.parts) > 1 for path, _ in normalized):
            roots = {path.parts[0] for path, _ in normalized}
            if len(roots) == 1:
                normalized = [
                    (PurePosixPath(*path.parts[1:]), content) for path, content in normalized
                ]
        paths = [path for path, _ in normalized]
        if len(set(paths)) != len(paths):
            raise TeamError("SKILL_INVALID", "Skill 文件夹包含重复路径")
        if PurePosixPath("SKILL.md") not in set(paths):
            raise TeamError("SKILL_INVALID", "Skill 文件夹根目录必须包含 SKILL.md")
        return normalized

    def _snapshot_uploaded_skill(
        self, owner: str, files: list[tuple[str, bytes]]
    ) -> dict[str, Any]:
        normalized = self._normalize_upload_files(files)
        total = sum(len(content) for _, content in normalized)
        if len(normalized) > 128 or total > 4 * 1024 * 1024:
            raise TeamError("SKILL_FILE_LIMIT", "Skill 文件夹最多 128 个文件且不超过 4 MiB")
        for relative, content in normalized:
            if len(content) > self.settings.skills.max_file_bytes:
                raise TeamError("SKILL_FILE_LIMIT", f"文件 {relative} 超过大小上限")
        with tempfile.TemporaryDirectory(prefix="orbit-skill-upload-") as directory:
            staging = Path(directory) / "upload"
            staging.mkdir()
            for relative, content in normalized:
                destination = staging / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            header = read_frontmatter(staging / "SKILL.md")
            metadata = parse_metadata(header, "upload", strict_names=False)
            named = Path(directory) / metadata.name
            staging.rename(named)
            return self._snapshot_skill(owner, named, source_label=f"upload:{metadata.name}")

    async def register_skill_files(self, owner: str, files: list[tuple[str, bytes]]) -> AssetRecord:
        async with self._mutation:
            data = await asyncio.to_thread(self._snapshot_uploaded_skill, owner, files)
            existing = await self.store.assets(owner, "skill")
            if any(asset.data["name"] == data["name"] for asset in existing):
                raise TeamError("SKILL_EXISTS", "已有同名 Skill，请编辑已有版本", 409)
            return await self.store.save_asset(owner, "skill", data)

    async def register_skill(self, owner: str, path: str) -> AssetRecord:
        async with self._mutation:
            data = await asyncio.to_thread(self._snapshot_skill, owner, Path(path))
            existing = await self.store.assets(owner, "skill")
            if any(asset.data["name"] == data["name"] for asset in existing):
                raise TeamError("SKILL_EXISTS", "已有同名 Skill，请编辑已有版本", 409)
            return await self.store.save_asset(owner, "skill", data)

    async def edit_skill(self, owner: str, asset_id: str, edit: SkillEdit) -> AssetRecord:
        async with self._mutation:
            previous = await self.store.asset(owner, "skill", asset_id)
            if previous.revision != edit.revision:
                raise TeamError("STALE_CONFIG", "配置已变化，请刷新后重试", 409)
            data = await asyncio.to_thread(
                self._snapshot_skill, owner, Path(previous.data["directory"]), edit.content
            )
            data["source"] = previous.data["source"]
            return await self.store.save_asset(
                owner, "skill", data, asset_id=asset_id, expected_revision=edit.revision
            )

    @staticmethod
    def validate_connection(value: McpRegistration) -> None:
        parsed = urlsplit(value.url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise TeamError("MCP_URL_INVALID", "请输入不含凭据、查询参数和片段的 HTTP(S) 地址")

    async def save_connection(
        self, owner: str, value: McpRegistration, asset_id: str | None = None
    ) -> AssetRecord:
        self.validate_connection(value)
        data = value.model_dump(exclude={"revision"})
        data.update(status="untested", error=None, tools=[])
        if asset_id:
            old = await self.store.asset(owner, "mcp", asset_id)
            if (old.data["url"], old.data.get("credential_env")) == (
                value.url,
                value.credential_env,
            ):
                data.update({key: old.data[key] for key in ("status", "error", "tools")})
        return await self.store.save_asset(
            owner, "mcp", data, asset_id=asset_id, expected_revision=value.revision
        )

    async def discover_connection(self, owner: str, asset_id: str) -> AssetRecord:
        previous = await self.store.asset(owner, "mcp", asset_id)
        data = dict(previous.data)
        headers = {"Accept-Encoding": "identity"}
        try:
            if data.get("credential_env"):
                headers["Authorization"] = "Bearer " + environment_value(data["credential_env"])
            budget = ResponseBudget(1024 * 1024)
            async with asyncio.timeout(15):
                async with httpx.AsyncClient(
                    headers=headers,
                    trust_env=False,
                    transport=BoundedTransport(budget),
                    timeout=10,
                ) as client:
                    async with streamable_http_client(data["url"], http_client=client) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            tools: list[dict[str, Any]] = []
                            cursor = None
                            seen: set[str] = set()
                            while True:
                                result = await session.list_tools(cursor=cursor)
                                for tool in result.tools:
                                    Draft202012Validator.check_schema(tool.inputSchema)
                                    item = {
                                        "name": tool.name,
                                        "description": (tool.description or tool.name)[:2000],
                                        "input_schema": tool.inputSchema,
                                        "permission": "writable",
                                        "confirmed": False,
                                    }
                                    old = next(
                                        (t for t in data["tools"] if t["name"] == tool.name), None
                                    )
                                    if old and old["input_schema"] == tool.inputSchema:
                                        item.update(
                                            permission=old["permission"],
                                            confirmed=old.get("confirmed", False),
                                        )
                                    tools.append(item)
                                    if len(tools) > 128 or len(json.dumps(tools)) > 524288:
                                        raise TeamError("MCP_CATALOG_LIMIT", "工具目录超过大小上限")
                                cursor = result.nextCursor
                                if not cursor:
                                    break
                                if cursor in seen:
                                    raise TeamError("MCP_CATALOG_INVALID", "工具分页游标重复")
                                seen.add(cursor)
            if len({tool["name"] for tool in tools}) != len(tools):
                raise TeamError("MCP_CATALOG_INVALID", "远端返回重复工具名称")
            data.update(status="ready", error=None, tools=tools)
        except Exception as exc:
            # 网络异常可能包含认证头；仅向管理页返回可操作的固定说明。
            message = (
                str(exc)
                if isinstance(exc, TeamError)
                else "连接失败，请检查地址、服务状态和凭据配置"
            )
            data.update(status="error", error=message)
        return await self.store.save_asset(
            owner, "mcp", data, asset_id=asset_id, expected_revision=previous.revision
        )

    async def confirm_tools(self, owner: str, asset_id: str, policy: McpToolPolicy) -> AssetRecord:
        previous = await self.store.asset(owner, "mcp", asset_id)
        data = json.loads(json.dumps(previous.data))
        if set(policy.permissions) - {tool["name"] for tool in data["tools"]}:
            raise TeamError("TOOL_NOT_FOUND", "只能配置已经发现的工具")
        for tool in data["tools"]:
            if tool["name"] in policy.permissions:
                tool.update(permission=policy.permissions[tool["name"]], confirmed=True)
        return await self.store.save_asset(
            owner, "mcp", data, asset_id=asset_id, expected_revision=policy.revision
        )

    async def save_employee(
        self, owner: str, config: EmployeeConfig, asset_id: str | None = None
    ) -> AssetRecord:
        if "limits" not in config.model_fields_set:
            config = config.model_copy(
                update={"limits": self.settings.runtime.harness_budget.model_copy(deep=True)}
            )
        for skill_id in config.skills:
            skill = await self.store.asset(owner, "skill", skill_id)
            if not skill.enabled:
                raise TeamError("SKILL_DISABLED", "不能绑定已停用的 Skill")
        for connection_id, names in config.mcp.items():
            connection = await self.store.asset(owner, "mcp", connection_id)
            if not connection.enabled or connection.data["status"] != "ready":
                raise TeamError("MCP_UNAVAILABLE", "请先启用 MCP 并测试连接")
            available = {item["name"] for item in connection.data["tools"] if item.get("confirmed")}
            if len(set(names)) != len(names) or set(names) - available:
                raise TeamError("MCP_TOOL_UNAVAILABLE", "工具尚未发现或未经人工确认读写权限")
        local = {tool.config.name for tool in self.registry.list() if tool.config.kind != "mcp"}
        if set(config.tools) - local:
            raise TeamError("TOOL_NOT_FOUND", "本地工具尚未注册")
        for delegate_id in config.delegates:
            delegate = await self.store.asset(owner, "agent", delegate_id)
            if not delegate.enabled or delegate.id == asset_id:
                raise TeamError("DELEGATE_UNAVAILABLE", "不能委派给停用员工或自己")
        if not config.personal and config.delegates:
            raise TeamError("DELEGATION_POLICY", "员工协作请通过个人 Agent 安排")
        caps = self.settings.runtime.harness_budget.model_dump()
        if any(value > caps[key] for key, value in config.limits.model_dump().items()):
            raise TeamError("LIMIT_POLICY", "Agent 预算不能超过服务上限")
        return await self.store.save_asset(
            owner,
            "agent",
            config.model_dump(exclude={"revision"}),
            asset_id=asset_id,
            expected_revision=config.revision,
        )

    async def delete_agent(
        self, owner: str, asset_id: str, revision: int | None = None
    ) -> AssetRecord:
        async with self._mutation:
            return await self.store.delete_agent(owner, asset_id, revision)

    async def toggle(
        self, owner: str, kind: AssetKind, asset_id: str, revision: int, enabled: bool
    ) -> AssetRecord:
        old = await self.store.asset(owner, kind, asset_id)
        return await self.store.save_asset(
            owner, kind, old.data, asset_id=asset_id, expected_revision=revision, enabled=enabled
        )

    async def inventory(self, owner: str) -> dict[str, Any]:
        skills = await self.store.assets(owner, "skill")
        connections = await self.store.assets(owner, "mcp")
        agents = await self.store.assets(owner, "agent")
        result: dict[str, Any] = {"skills": [], "mcp": [], "agents": []}
        for key, records in (("skills", skills), ("mcp", connections), ("agents", agents)):
            for asset in records:
                payload = asset.model_dump(exclude={"owner"})
                payload["used_by"] = [
                    {"id": agent.id, "name": agent.data["name"]}
                    for agent in agents
                    if (key == "skills" and asset.id in agent.data["skills"])
                    or (key == "mcp" and asset.id in agent.data["mcp"])
                    or (key == "agents" and asset.id in agent.data["delegates"])
                ]
                result[key].append(payload)
        result["local_tools"] = [
            {
                "name": tool.config.name,
                "description": tool.config.description,
                "permission": tool.config.permission,
            }
            for tool in self.registry.list()
            if tool.config.kind != "mcp"
        ]
        return result
