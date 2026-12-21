"""员工会话使用独立目录；组织派单与原有 Subagent 权限模型分别处理。"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from orbit.agent.session_dispatch import PreparedCall, SessionDispatcher
from orbit.domain.harness import HarnessError, SessionRecord
from orbit.domain.models import Action, Principal, ToolResult
from orbit.domain.team import TeamError
from orbit.security.exceptions import AccessDenied
from orbit.security.redaction import Redactor
from orbit.skills.catalog import SkillCatalog
from orbit.tools.base import ToolRegistry
from orbit.tools.callback import ToolInvocation

if TYPE_CHECKING:
    from orbit.application.team_service import TeamService


class EmployeeDispatcher(SessionDispatcher):
    def __init__(
        self,
        registry: ToolRegistry,
        skills: SkillCatalog,
        redactor: Redactor,
        effective: Callable[[], Principal],
        denied: Callable[[SessionRecord, Action, str], None],
    ) -> None:
        super().__init__(registry, skills, redactor)
        self.effective, self.denied = effective, denied

    def catalog(self, session: SessionRecord, principal: Principal) -> dict[str, Any]:
        return super().catalog(session, self.effective())

    def prepare(self, session: SessionRecord, action: Action, principal: Principal) -> PreparedCall:
        normalized = self.normalize(action)
        if normalized.name == "request_capability":
            self.denied(session, normalized, "CAPABILITY_REQUIRED")
            return self._permission_wait(session)
        try:
            return super().prepare(session, action, self.effective())
        except (HarnessError, AccessDenied, KeyError) as exc:
            code = exc.code if isinstance(exc, HarnessError) else "PERMISSION_DENIED"
            if code in {
                "PERMISSION_DENIED",
                "SKILL_ACCESS_DENIED",
                "SKILL_UNAVAILABLE",
                "TOOL_UNAVAILABLE",
            }:
                self.denied(session, self.normalize(action), code)
                return self._permission_wait(session)
            raise

    def _permission_wait(self, session: SessionRecord) -> PreparedCall:
        # 复用持久化交互停车，不能在后台轮询发现缺权前继续消耗模型预算。
        action = Action(
            kind="tool",
            name="ask_user",
            arguments={
                "question": "当前任务缺少获准能力，请在管理页确认授权后继续。",
            },
        )
        return super().prepare(session, action, self.effective())


class TeamDispatcher(SessionDispatcher):
    """单个 Harness 调度多个员工，按不可变配置版本选择各自的 Dispatcher。"""

    def __init__(self, registry: ToolRegistry, skills: SkillCatalog, redactor: Redactor) -> None:
        super().__init__(registry, skills, redactor)
        self.employees: dict[str, EmployeeDispatcher] = {}

    def for_session(self, session: SessionRecord) -> EmployeeDispatcher:
        try:
            return self.employees[session.agent.name]
        except KeyError as exc:
            raise HarnessError("AGENT_UNAVAILABLE", "员工的配置版本暂不可用") from exc

    def catalog(self, session: SessionRecord, principal: Principal) -> dict[str, Any]:
        return self.for_session(session).catalog(session, principal)

    def prepare(self, session: SessionRecord, action: Action, principal: Principal) -> PreparedCall:
        return self.for_session(session).prepare(session, action, principal)

    async def execute(
        self, session: SessionRecord, call: PreparedCall, invocation: ToolInvocation | None = None
    ) -> ToolResult:
        return await self.for_session(session).execute(session, call, invocation)


class TeamExtensions:
    def __init__(self, service: "TeamService") -> None:
        self.service = service

    @staticmethod
    def permission(name: str) -> str:
        return "readonly"

    def definitions(self, session: SessionRecord) -> list[dict[str, Any]]:
        job = self.service.by_session.get(session.id)
        if not job:
            return []
        config = job.snapshot["agent"]["data"]
        result = []
        if config["personal"]:
            result.append(
                {
                    "name": "list_agents",
                    "description": "查看当前团队中已启用的 Agent 名单、职责和是否可派单（只读）。",
                    "input_schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {},
                    },
                }
            )
            employees = self.service.delegate_directory(job)
            if employees:
                descriptions = "；".join(
                    f"{item['id']}：{item['name']}，{item['description']}" for item in employees
                )
                result.append(
                    {
                        "name": "delegate_employee",
                        "description": "异步派发任务，返回接收回执。员工目录：" + descriptions,
                        "input_schema": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "employee_id": {
                                    "type": "string",
                                    "enum": [v["id"] for v in employees],
                                },
                                "text": {"type": "string", "minLength": 1, "maxLength": 12000},
                                "inputs": {"type": "object"},
                                "depends_on": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "maxItems": 8,
                                },
                            },
                            "required": ["employee_id", "text"],
                        },
                    }
                )
        else:
            result.append(
                {
                    "name": "request_assistance",
                    "description": "请个人 Agent 协调其他员工协助，结果到达后再继续当前任务。",
                    "input_schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "text": {"type": "string", "minLength": 1, "maxLength": 8000}
                        },
                        "required": ["text"],
                    },
                }
            )
        result.append(
            {
                "name": "request_capability",
                "description": "缺少必要能力时请求用户在管理页授权，暂停任务并保留进度。",
                "input_schema": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "reason": {"type": "string", "minLength": 1, "maxLength": 2000},
                    },
                    "required": ["reason"],
                },
            }
        )
        return result

    async def execute(self, session: SessionRecord, action: Action, call_id: str) -> ToolResult:
        job = self.service.by_session[session.id]
        try:
            if action.name == "list_agents":
                agents = await self.service.store.assets(job.owner, "agent")
                delegates = set(job.snapshot["agent"]["data"].get("delegates", []))
                return ToolResult(
                    ok=True,
                    output={
                        "agents": [
                            {
                                "id": agent.id,
                                "name": agent.data.get("name", ""),
                                "description": agent.data.get("description", ""),
                                "personal": bool(agent.data.get("personal")),
                                "can_delegate": agent.id in delegates,
                            }
                            for agent in agents
                            if agent.enabled
                        ]
                    },
                )
            if action.name == "delegate_employee":
                child = await self.service.delegate(
                    job,
                    action.arguments["employee_id"],
                    action.arguments["text"],
                    action.arguments.get("inputs", {}),
                    call_id,
                    action.arguments.get("depends_on", []),
                )
                return ToolResult(ok=True, output={"task_id": child.id, "status": child.status})
            if action.name == "request_assistance":
                child = await self.service.assistance(job, action.arguments["text"], call_id)
                return ToolResult(ok=True, output={"task_id": child.id, "status": "accepted"})
            if action.name == "request_capability":
                self.service.denials[session.id] = {"reason": action.arguments["reason"]}
                return ToolResult(ok=True, output={"status": "waiting_permission"})
            return ToolResult.failure("UNSUPPORTED_ACTION", "不支持的团队操作")
        except TeamError as exc:
            if exc.code in {"DELEGATE_DENIED", "ASSET_DISABLED", "CAPABILITY_REQUIRED"}:
                self.service.denials[session.id] = {"reason": str(exc)}
            return ToolResult.failure(exc.code, str(exc))
