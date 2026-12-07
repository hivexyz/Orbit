"""文档 Skill 的激活与资源操作；脚本只使用部署方注册的 CLI 能力。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

from orbit.domain.models import Principal, ToolResult
from orbit.domain.tokens import estimate_tokens
from orbit.skills.catalog import SkillCatalog
from orbit.skills.models import SkillError
from orbit.skills.resources import read_resource, resolve_resource

if TYPE_CHECKING:
    from orbit.agent.context import ExecutionContext


class SkillRuntime:
    def __init__(self, catalog: SkillCatalog) -> None:
        self.catalog = catalog

    def visible(self, principal: Principal, *, explicit: bool = False) -> list[dict[str, str]]:
        return [
            entry.disclosure()
            for entry in self.catalog.list()
            if ("*" in principal.allowed_skills or entry.name in principal.allowed_skills)
            and (explicit or not entry.metadata.disable_model_invocation)
        ]

    def tool_definitions(
        self, principal: Principal, active_names: list[str]
    ) -> list[dict[str, Any]]:
        names = sorted({entry["name"] for entry in self.visible(principal)} | set(active_names))
        if not names:
            return []
        common = {"name": {"type": "string", "enum": names}}
        return [
            {
                "name": "activate_skill",
                "description": "按需加载 Skill 指令，并保护其持续存在于上下文",
                "input_schema": {
                    "type": "object",
                    "properties": common,
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "read_skill_resource",
                "description": "读取已激活 Skill 内的相对资源文件",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        **common,
                        "path": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 16384},
                    },
                    "required": ["name", "path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "run_skill_script",
                "description": "通过已注册 CLI 工具执行 Skill 中被绑定的脚本",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        **common,
                        "path": {"type": "string"},
                        "arguments": {"type": "object"},
                    },
                    "required": ["name", "path"],
                    "additionalProperties": False,
                },
            },
        ]

    def _authorize(self, name: str, context: ExecutionContext, *, explicit: bool = False) -> None:
        skill = self.catalog.get(name)
        if (
            "*" not in context.principal.allowed_skills
            and name not in context.principal.allowed_skills
        ):
            raise SkillError("SKILL_ACCESS_DENIED", "调用方没有这个 Skill 的权限")
        if explicit and not skill.metadata.user_invocable:
            raise SkillError("SKILL_ACCESS_DENIED", "这个 Skill 不允许用户直接调用")
        if (
            not explicit
            and skill.metadata.disable_model_invocation
            and name not in context.memory.active_skills
        ):
            raise SkillError("SKILL_ACCESS_DENIED", "这个 Skill 只能由用户显式激活")

    async def activate(
        self, name: str, context: ExecutionContext, *, explicit: bool = False
    ) -> ToolResult:
        try:
            self._authorize(name, context, explicit=explicit)
            if name in context.memory.active_skills:
                return ToolResult(
                    ok=True, cached=True, output={"name": name, "already_active": True}
                )
            if len(context.memory.active_skills) >= self.catalog.config.max_active:
                raise SkillError("SKILL_ACTIVE_LIMIT", "同时激活的 Skill 数量达到上限")
            context.budget.consume_tool()
            context.step = context.budget.usage.tool_calls
            active = await asyncio.to_thread(self.catalog.activate, name)
            active.instructions = context.redactor.text(active.instructions)
            pinned = [entry.model_context() for entry in context.memory.active_skills.values()] + [
                active.model_context()
            ]
            if estimate_tokens(pinned) >= context.memory.config.max_context_tokens:
                raise SkillError("SKILL_CONTEXT_LIMIT", "Skill 正文无法完整放入模型上下文")
            context.memory.active_skills[name] = active
            context.skill_name = name
            await context.emit(
                "skill_activated",
                {
                    "name": name,
                    "content_hash": active.content_hash,
                    "resource_count": len(active.resources),
                    "explicit": explicit,
                },
            )
            return ToolResult(
                ok=True,
                output={
                    "name": name,
                    "content_hash": active.content_hash,
                    "resources": active.resources,
                    "instructions_protected": True,
                },
            )
        except SkillError as exc:
            await context.emit("skill_rejected", {"name": name, "code": exc.code})
            return ToolResult.failure(exc.code, str(exc))

    async def resource(
        self, name: str, arguments: dict[str, Any], context: ExecutionContext
    ) -> ToolResult:
        try:
            self._authorize(name, context)
            if name not in context.memory.active_skills:
                raise SkillError("SKILL_NOT_ACTIVE", "请先激活 Skill 再读取资源")
            if set(arguments) - {"path", "offset", "limit"} or not isinstance(
                arguments.get("path"), str
            ):
                raise SkillError("INVALID_ARGUMENTS", "资源参数需要相对 path 和可选分页参数")
            if any(
                type(arguments[key]) is not int for key in ("offset", "limit") if key in arguments
            ):
                raise SkillError("INVALID_ARGUMENTS", "资源分页参数必须为整数")
            context.budget.consume_tool()
            context.step = context.budget.usage.tool_calls
            definition = self.catalog.get(name)
            output = await asyncio.to_thread(
                read_resource,
                definition.root,
                arguments["path"],
                self.catalog.config.max_file_bytes,
                offset=arguments.get("offset", 0),
                limit=arguments.get("limit", 4096),
            )
            output = context.redactor.redact(output)
            await context.emit(
                "skill_resource_read",
                {"name": name, "path": arguments["path"], "offset": arguments.get("offset", 0)},
            )
            return ToolResult(ok=True, output=output)
        except SkillError as exc:
            return ToolResult.failure(exc.code, str(exc))

    async def script(
        self, name: str, arguments: dict[str, Any], context: ExecutionContext
    ) -> ToolResult:
        try:
            self._authorize(name, context)
            if name not in context.memory.active_skills:
                raise SkillError("SKILL_NOT_ACTIVE", "请先激活 Skill 再调用脚本")
            if set(arguments) - {"path", "arguments"} or not isinstance(arguments.get("path"), str):
                raise SkillError("INVALID_ARGUMENTS", "脚本参数需要 path 和 arguments 对象")
            payload = arguments.get("arguments", {})
            if not isinstance(payload, dict):
                raise SkillError("INVALID_ARGUMENTS", "脚本 arguments 必须为对象")
            binding = next(
                (
                    item
                    for item in self.catalog.config.script_bindings
                    if item.skill == name and item.path == arguments["path"]
                ),
                None,
            )
            if binding is None:
                raise SkillError("SKILL_SCRIPT_NOT_REGISTERED", "该脚本没有部署方提供的工具绑定")
            path = resolve_resource(self.catalog.get(name).root, binding.path)
            tool = context.registry.get(binding.tool)
            if tool.config.kind != "cli" or not any(
                (Path(tool.config.workdir or ".") / part).resolve() == path
                for part in tool.config.command[1:]
                if not part.startswith("-")
            ):
                raise SkillError("SKILL_SCRIPT_BINDING_INVALID", "工具命令没有指向这个 Skill 脚本")
            await context.emit(
                "skill_script_call", {"name": name, "path": binding.path, "tool": binding.tool}
            )
            # 由统一工具入口执行，权限、参数、超时、输出预算与写操作限制继续生效。
            return await context.call_tool(binding.tool, payload)
        except KeyError:
            return ToolResult.failure("SKILL_SCRIPT_BINDING_INVALID", "绑定的工具未注册")
        except SkillError as exc:
            return ToolResult.failure(exc.code, str(exc))
