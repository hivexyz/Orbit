"""解析受控动作，执行前重新校验工具、Skill、参数和调用方权限。"""

import asyncio
import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from orbit.domain.harness import HarnessError, SessionRecord, digest
from orbit.domain.models import Action, Principal, ToolResult
from orbit.domain.session_ports import SessionExtensions
from orbit.security.exceptions import AccessDenied
from orbit.security.policy import authorize
from orbit.security.redaction import Redactor
from orbit.skills.catalog import SkillCatalog
from orbit.skills.models import SkillError
from orbit.skills.resources import (
    read_resource,
    resolve_resource,
    resource_digest,
    resource_inventory,
)
from orbit.tools.base import Tool, ToolRegistry
from orbit.tools.callback import ToolInvocation
from orbit.tools.execution import ExecutionBackend, LocalExecutionBackend


@dataclass
class PreparedCall:
    action: Action
    tool: Tool | None
    arguments: dict[str, Any]
    permission: str
    fingerprint: str


class SessionDispatcher:
    def __init__(self, registry: ToolRegistry, skills: SkillCatalog, redactor: Redactor) -> None:
        self.registry = registry
        self.skills = skills
        self.redactor = redactor
        self.extensions: SessionExtensions | None = None
        self.backend: ExecutionBackend = LocalExecutionBackend()

    @staticmethod
    def normalize(action: Action) -> Action:
        aliases = {
            "load_skill": "skill",
            "activate_skill": "skill",
            "read_skill_resource": "skill_resource",
            "run_skill_script": "skill_script",
        }
        if action.kind == "tool" and action.name in aliases:
            name = action.arguments.get("name")
            if not isinstance(name, str):
                raise HarnessError("INVALID_ARGUMENTS", "Skill 操作缺少 name")
            return Action.model_validate(
                {
                    "kind": aliases[action.name],
                    "name": name,
                    "arguments": {
                        key: value for key, value in action.arguments.items() if key != "name"
                    },
                }
            )
        return action

    def _skill(self, session: SessionRecord, name: str, principal: Principal) -> None:
        if (
            name not in session.agent.skills
            or name in self.skills.config.disabled
            or name in session.disabled_skills
        ):
            raise HarnessError("SKILL_UNAVAILABLE", "这个 Skill 未被当前 Agent 选择")
        for policy in (session.principal, principal):
            if "*" not in policy.allowed_skills and name not in policy.allowed_skills:
                raise HarnessError("SKILL_ACCESS_DENIED", "调用方没有这个 Skill 的权限")
        definition = self.skills.get(name)
        if definition.metadata.disable_model_invocation and not session.loaded_skills.get(
            name, {}
        ).get("explicitly_activated"):
            raise HarnessError("SKILL_ACCESS_DENIED", "这个 Skill 禁止模型自动激活")

    def prepare(
        self,
        session: SessionRecord,
        action: Action,
        principal: Principal,
    ) -> PreparedCall:
        action = self.normalize(action)
        tool: Tool | None = None
        args = action.arguments
        policy: Any = {"kind": action.kind, "name": action.name}
        permission = "readonly"
        try:
            if action.kind.startswith("skill"):
                name = action.name or ""
                self._skill(session, name, principal)
                definition = self.skills.get(name)
                policy["header_hash"] = definition.header_hash
                if action.kind == "skill" and args:
                    raise HarnessError("INVALID_ARGUMENTS", "激活 Skill 只需要名称")
                if action.kind != "skill" and name not in session.loaded_skills:
                    raise HarnessError("SKILL_NOT_ACTIVE", "请先加载这个 Skill")
                if action.kind in {"skill_resource", "skill_script"}:
                    relative = args.get("path")
                    inventory = session.loaded_skills[name].get("resource_digests", {})
                    if not isinstance(relative, str) or relative not in inventory:
                        raise HarnessError("SKILL_RESOURCE_NOT_FOUND", "资源不在加载时的目录中")
                    current_hash = resource_digest(
                        definition.root, relative, self.skills.config.max_file_bytes
                    )
                    if inventory[relative] != current_hash:
                        raise HarnessError(
                            "SKILL_RESOURCE_CHANGED", "资源在加载后发生变化，请使用新会话"
                        )
                    policy["resource_digest"] = current_hash
                if action.kind == "skill_resource":
                    if set(args) - {"path", "offset", "limit"}:
                        raise HarnessError("INVALID_ARGUMENTS", "资源读取包含未知参数")
                    path = args.get("path")
                    offset, limit = args.get("offset", 0), args.get("limit", 4096)
                    if (
                        not isinstance(path, str)
                        or type(offset) is not int
                        or type(limit) is not int
                        or offset < 0
                        or not 1 <= limit <= 16384
                    ):
                        raise HarnessError("INVALID_ARGUMENTS", "资源路径或分页参数无效")
                    resolve_resource(definition.root, path)
                if action.kind == "skill_script":
                    if set(args) - {"path", "arguments"}:
                        raise HarnessError("INVALID_ARGUMENTS", "脚本调用包含未知参数")
                    binding = next(
                        (
                            item
                            for item in self.skills.config.script_bindings
                            if item.skill == name and item.path == args.get("path")
                        ),
                        None,
                    )
                    if binding is None:
                        raise HarnessError("SKILL_SCRIPT_NOT_REGISTERED", "脚本没有工具绑定")
                    path = resolve_resource(definition.root, binding.path)
                    tool = self.registry.get(binding.tool)
                    if tool.config.kind != "cli" or not any(
                        (Path(tool.config.workdir or ".") / part).resolve() == path
                        for part in tool.config.command[1:]
                        if not part.startswith("-")
                    ):
                        raise HarnessError("SKILL_SCRIPT_BINDING_INVALID", "工具未指向这个脚本")
                    args = action.arguments.get("arguments", {})
                    if not isinstance(args, dict):
                        raise HarnessError("INVALID_ARGUMENTS", "脚本 arguments 必须为对象")
            elif action.kind == "tool" and action.name == "ask_user":
                if set(args) - {"question", "options"}:
                    raise HarnessError("INVALID_ARGUMENTS", "提问包含未知参数")
                question, options = args.get("question"), args.get("options", [])
                if (
                    not isinstance(question, str)
                    or not question.strip()
                    or len(question) > 4000
                    or not isinstance(options, list)
                    or len(options) > 10
                    or any(not isinstance(item, str) or len(item) > 1000 for item in options)
                ):
                    raise HarnessError("INVALID_ARGUMENTS", "问题或选项格式无效")
            elif action.kind == "tool" and action.name == "read_history":
                if set(args) - {"sequence", "offset", "limit"}:
                    raise HarnessError("INVALID_ARGUMENTS", "历史读取包含未知参数")
                sequence, offset, limit = (
                    args.get("sequence"),
                    args.get("offset", 0),
                    args.get("limit", 4096),
                )
                if (
                    type(sequence) is not int
                    or type(offset) is not int
                    or type(limit) is not int
                    or sequence < 1
                    or offset < 0
                    or not 1 <= limit <= 16384
                ):
                    raise HarnessError("INVALID_ARGUMENTS", "历史读取参数无效")
            elif action.kind == "tool":
                extension_definition = (
                    next(
                        (
                            item
                            for item in self.extensions.definitions(session)
                            if item["name"] == action.name
                        ),
                        None,
                    )
                    if self.extensions
                    else None
                )
                if extension_definition:
                    if any(
                        Draft202012Validator(extension_definition["input_schema"]).iter_errors(args)
                    ):
                        raise HarnessError("INVALID_ARGUMENTS", "扩展工具参数不符合 schema")
                    permission = (
                        self.extensions.permission(action.name or "")
                        if self.extensions
                        else "readonly"
                    )
                    policy = extension_definition
                else:
                    tool = self.registry.get(action.name or "")
            else:
                raise HarnessError("UNSUPPORTED_ACTION", "会话不支持这个动作类型")
            if tool:
                if tool.config.name not in session.agent.tools:
                    raise HarnessError("TOOL_UNAVAILABLE", "工具未被当前 Agent 选择")
                for policy_principal in (session.principal, principal):
                    authorize(policy_principal, tool.config)
                errors = tool.validate(args)
                if errors:
                    raise HarnessError("INVALID_ARGUMENTS", "; ".join(errors))
                permission = tool.config.permission
                code_digests = {}
                if tool.config.kind == "cli":
                    for part in tool.config.command[1:]:
                        path = (Path(tool.config.workdir or ".") / part).resolve()
                        if (
                            part.startswith("-")
                            or not path.is_file()
                            or path.suffix
                            not in {
                                ".py",
                                ".sh",
                                ".js",
                                ".mjs",
                                ".cjs",
                            }
                        ):
                            continue
                        try:
                            with path.open("rb") as stream:
                                data = stream.read(1024 * 1024 + 1)
                        except OSError as exc:
                            raise HarnessError(
                                "TOOL_CODE_UNAVAILABLE", "工具代码文件不可读取"
                            ) from exc
                        if len(data) > 1024 * 1024:
                            raise HarnessError("TOOL_CODE_LIMIT", "工具代码超出指纹校验预算")
                        code_digests[part] = hashlib.sha256(data).hexdigest()
                policy = {
                    "tool": tool.config.model_dump(mode="json"),
                    "code_digests": code_digests,
                    "skill": policy if action.kind.startswith("skill") else None,
                    "execution": self.backend.capabilities(),
                }
        except KeyError as exc:
            raise HarnessError("TOOL_UNAVAILABLE", "工具或 Skill 不存在") from exc
        except AccessDenied as exc:
            raise HarnessError("PERMISSION_DENIED", str(exc)) from exc
        except SkillError as exc:
            raise HarnessError(exc.code, str(exc)) from exc
        fingerprint = digest(
            {
                "agent": session.agent.fingerprint,
                "policy": policy,
                "session_principal": session.principal.model_dump(),
                "principal": principal.model_dump(),
            }
        )
        return PreparedCall(action, tool, args, permission, fingerprint)

    def catalog(self, session: SessionRecord, principal: Principal) -> dict[str, Any]:
        tools = []
        for tool in self.registry.list():
            if tool.config.name not in session.agent.tools:
                continue
            try:
                authorize(session.principal, tool.config)
                authorize(principal, tool.config)
            except AccessDenied:
                continue
            tools.append(
                {
                    "name": tool.config.name,
                    "description": tool.config.description,
                    "input_schema": tool.config.input_schema,
                }
            )
        visible = []
        for name in session.agent.skills:
            try:
                self._skill(session, name, principal)
                visible.append(self.skills.get(name).disclosure())
            except (HarnessError, SkillError, KeyError):
                continue
        common = {"name": {"type": "string", "enum": [item["name"] for item in visible]}}
        if visible:
            for name, description, properties, required in [
                ("load_skill", "按需加载 Skill 指令", common, ["name"]),
                (
                    "read_skill_resource",
                    "读取已加载 Skill 的资源",
                    {
                        **common,
                        "path": {"type": "string"},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 16384},
                    },
                    ["name", "path"],
                ),
                (
                    "run_skill_script",
                    "通过注册工具执行 Skill 脚本",
                    {**common, "path": {"type": "string"}, "arguments": {"type": "object"}},
                    ["name", "path"],
                ),
            ]:
                tools.append(
                    {
                        "name": name,
                        "description": description,
                        "input_schema": {
                            "type": "object",
                            "properties": properties,
                            "required": required,
                            "additionalProperties": False,
                        },
                    }
                )
        tools.append(
            {
                "name": "ask_user",
                "description": "暂停并向用户提问",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
                    },
                    "required": ["question"],
                    "additionalProperties": False,
                },
            }
        )
        tools.append(
            {
                "name": "read_history",
                "description": "分页读取本会话的原始历史记录",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "sequence": {"type": "integer", "minimum": 1},
                        "offset": {"type": "integer", "minimum": 0},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 16384},
                    },
                    "required": ["sequence"],
                    "additionalProperties": False,
                },
            }
        )
        if self.extensions:
            tools.extend(self.extensions.definitions(session))
        return {"tools": tools, "skills": visible}

    async def execute(
        self,
        session: SessionRecord,
        call: PreparedCall,
        invocation: ToolInvocation | None = None,
    ) -> ToolResult:
        if call.tool:
            result = await self.backend.execute(call.tool, deepcopy(call.arguments), invocation)
            for attempt in range(1, call.tool.config.retry.max_attempts):
                if not (
                    call.tool.config.idempotent
                    and call.permission == "readonly"
                    and result.error
                    and result.error.retryable
                    and invocation
                    and invocation.admit_retry
                ):
                    break
                await asyncio.sleep(
                    call.tool.config.retry.initial_delay_seconds * 2 ** (attempt - 1)
                )
                if not await invocation.admit_retry():
                    break
                result = await self.backend.execute(call.tool, deepcopy(call.arguments), invocation)
            try:
                encoded = json.dumps(result.output, ensure_ascii=False, allow_nan=False).encode()
            except (TypeError, ValueError):
                return ToolResult.failure("INVALID_OUTPUT", "工具输出不是合法 JSON")
            if len(encoded) > call.tool.config.output_max_bytes:
                return ToolResult.failure("OUTPUT_LIMIT", "工具输出超过大小上限")
            return ToolResult.model_validate(self.redactor.redact(result.model_dump(mode="json")))
        name = call.action.name or ""
        if self.extensions and name in {
            item["name"] for item in self.extensions.definitions(session)
        }:
            assert session.turn is not None
            return await self.extensions.execute(session, call.action, session.turn.queue[0].id)
        if call.action.kind == "tool" and name == "read_history":
            item = next(
                (
                    value
                    for value in session.history
                    if value.sequence == call.arguments["sequence"]
                ),
                None,
            )
            if item is None:
                return ToolResult.failure("HISTORY_NOT_FOUND", "历史记录不存在")
            content = item.model_dump_json()
            offset, limit = call.arguments.get("offset", 0), call.arguments.get("limit", 4096)
            return ToolResult(
                ok=True,
                output={
                    "sequence": item.sequence,
                    "content": content[offset : offset + limit],
                    "total_chars": len(content),
                    "next_offset": offset + limit if offset + limit < len(content) else None,
                },
            )
        try:
            if call.action.kind == "skill":
                if (
                    name not in session.loaded_skills
                    and len(session.loaded_skills) >= self.skills.config.max_active
                ):
                    raise HarnessError("SKILL_ACTIVE_LIMIT", "同时加载的 Skill 数量达到上限")
                active = await asyncio.to_thread(self.skills.activate, name)
                value = self.redactor.redact(active.model_dump(mode="json"))
                value["resource_digests"] = await asyncio.to_thread(
                    resource_inventory,
                    self.skills.get(name).root,
                    active.resources,
                    self.skills.config.max_file_bytes,
                )
                if session.loaded_skills.get(name, {}).get("explicitly_activated"):
                    value["explicitly_activated"] = True
                if name in session.loaded_skills and session.loaded_skills[name] != value:
                    raise HarnessError("SKILL_CHANGED", "Skill 已改变，请使用新会话")
                session.loaded_skills[name] = value
                return ToolResult(ok=True, output=value)
            if call.action.kind == "skill_resource":
                active = await asyncio.to_thread(self.skills.activate, name)
                if active.content_hash != session.loaded_skills[name].get("content_hash"):
                    raise HarnessError("SKILL_CHANGED", "已加载的 Skill 已改变，请使用新会话")
                resource_output = await asyncio.to_thread(
                    read_resource,
                    self.skills.get(name).root,
                    call.arguments["path"],
                    self.skills.config.max_file_bytes,
                    offset=call.arguments.get("offset", 0),
                    limit=call.arguments.get("limit", 4096),
                )
                return ToolResult(ok=True, output=self.redactor.redact(resource_output))
        except SkillError as exc:
            return ToolResult.failure(exc.code, str(exc))
        raise HarnessError("UNSUPPORTED_ACTION", "动作没有可执行后端")
