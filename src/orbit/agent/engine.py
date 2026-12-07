"""Agent 编排循环：调用决策器，协调执行、上下文、恢复和收尾。"""

import asyncio
import json
from collections import deque
from typing import Any

from jsonschema import Draft202012Validator

from orbit.agent.budget import BudgetExceeded
from orbit.agent.context import ExecutionContext
from orbit.agent.finalizer import Finalizer
from orbit.agent.recovery import RecoveryKind, RecoveryPolicy
from orbit.config.models import RecoveryConfig
from orbit.domain.models import Action, Error, TaskRequest, ToolResult
from orbit.llm.base import Planner, PlanningError
from orbit.llm.rules import RulePlanner
from orbit.security.exceptions import AccessDenied
from orbit.security.policy import authorize
from orbit.skills.catalog import SkillCatalog
from orbit.skills.runtime import SkillRuntime
from orbit.workflows.registry import WorkflowRegistry


class Agent:
    def __init__(
        self,
        planner: Planner,
        workflows: WorkflowRegistry | None = None,
        *,
        skills: SkillCatalog | None = None,
    ) -> None:
        self.planner = planner
        self.workflows = workflows or WorkflowRegistry()
        self.skills = skills or SkillCatalog()
        self.skill_runtime = SkillRuntime(self.skills)
        self.finalizer = Finalizer()
        self.recovery = RecoveryPolicy()

    def catalog(self, context: ExecutionContext) -> dict[str, Any]:
        available_tools = []
        for tool in context.registry.list():
            try:
                authorize(context.principal, tool.config)
            except AccessDenied:
                continue
            available_tools.append(
                {
                    "name": tool.config.name,
                    "description": tool.config.description,
                    "input_schema": tool.config.input_schema,
                    "permission": tool.config.permission,
                    "idempotent": tool.config.idempotent,
                }
            )
        names = {tool["name"] for tool in available_tools}
        available_workflows = [
            {
                "name": workflow.name,
                "description": workflow.description,
                "input_schema": workflow.input_schema,
            }
            for workflow in self.workflows.list()
            if set(workflow.required_tools).issubset(names)
        ]
        available_tools += self.skill_runtime.tool_definitions(
            context.principal, list(context.memory.active_skills)
        )
        return {
            "tools": available_tools,
            "skills": self.skill_runtime.visible(context.principal),
            "workflows": available_workflows,
        }

    async def run_workflow(
        self,
        context: ExecutionContext,
        name: str,
        arguments: dict[str, Any],
    ) -> ToolResult:
        try:
            skill = self.workflows.get(name)
        except KeyError:
            return ToolResult.failure("UNKNOWN_WORKFLOW", "Workflow 未注册")
        if any(Draft202012Validator(skill.input_schema).iter_errors(arguments)):
            return ToolResult.failure("INVALID_ARGUMENTS", "Workflow 输入不符合 schema")
        try:
            for tool_name in skill.required_tools:
                authorize(context.principal, context.registry.get(tool_name).config)
        except (KeyError, AccessDenied):
            return ToolResult.failure("SKILL_UNAVAILABLE", "Workflow 所需工具未注册或没有调用权限")
        previous_name = context.workflow_name
        previous_evidence = context.skill_evidence_ids
        context.workflow_name = name
        context.skill_evidence_ids = []
        try:
            await context.emit("workflow_start", {"arguments": arguments})
            result = await skill.run(context, arguments)
            result.evidence_ids = list(dict.fromkeys(context.skill_evidence_ids))
            if result.ok:
                issues = skill.validate_completion(result.output, arguments)
                if issues:
                    result = ToolResult.failure("SKILL_OUTPUT_INVALID", "; ".join(issues))
            await context.emit("workflow_end", result.model_dump(mode="json"))
            return result
        finally:
            context.workflow_name = previous_name
            context.skill_evidence_ids = previous_evidence

    async def execute(self, request: TaskRequest, context: ExecutionContext) -> ToolResult:
        try:
            return await self._execute(request, context)
        except BudgetExceeded as exc:
            await context.emit(
                "budget_exhausted",
                {"code": exc.code, "usage": context.budget.snapshot().model_dump()},
            )
            return self.finalizer.failure(
                context.memory,
                context.budget,
                Error(code=exc.code, message=str(exc)),
                reason="budget_exhausted",
            )

    async def _run_action(self, action: Action, context: ExecutionContext) -> ToolResult:
        if action.kind == "tool" and action.name in {
            "activate_skill",
            "read_skill_resource",
            "run_skill_script",
        }:
            definition = next(
                (
                    item
                    for item in self.skill_runtime.tool_definitions(
                        context.principal, list(context.memory.active_skills)
                    )
                    if item["name"] == action.name
                ),
                None,
            )
            if definition is None or any(
                Draft202012Validator(definition["input_schema"]).iter_errors(action.arguments)
            ):
                return ToolResult.failure(
                    "INVALID_ARGUMENTS", "Skill 操作不符合当前目录或参数 schema"
                )
            translated = {
                "activate_skill": "skill",
                "read_skill_resource": "skill_resource",
                "run_skill_script": "skill_script",
            }[action.name]
            arguments = {key: value for key, value in action.arguments.items() if key != "name"}
            action = Action.model_validate(
                {"kind": translated, "name": action.arguments["name"], "arguments": arguments}
            )
        if action.kind == "skill":
            if action.arguments:
                return ToolResult.failure(
                    "INVALID_ARGUMENTS", "激活 Skill 只需要名称，任务参数保留在 inputs 中"
                )
            return await self.skill_runtime.activate(action.name or "", context)
        if action.kind == "workflow":
            return await self.run_workflow(context, action.name or "", action.arguments)
        if action.kind == "skill_resource":
            return await self.skill_runtime.resource(action.name or "", action.arguments, context)
        if action.kind == "skill_script":
            return await self.skill_runtime.script(action.name or "", action.arguments, context)
        if action.kind == "evidence":
            if set(action.arguments) - {"offset", "limit"} or any(
                type(value) is not int for value in action.arguments.values()
            ):
                return ToolResult.failure("INVALID_ARGUMENTS", "证据分页参数必须为整数")
            return await context.read_evidence(action.name or "", **action.arguments)
        return await context.call_tool(action.name or "", action.arguments)

    async def _next_action(
        self, request: TaskRequest, catalog: dict[str, Any], context: ExecutionContext
    ) -> Action:
        if isinstance(self.planner, RulePlanner):
            return await self.planner.next_action(request, catalog, [])
        limit = context.memory.config.max_context_tokens
        available = limit - self.planner.input_estimate(request, catalog, []) - 32
        # 固定任务和工具 schema 不能裁剪；模型消息的二次 JSON 转义开销也要计入。
        while available > 0:
            try:
                history = context.memory.render(
                    context.budget.snapshot().model_dump(), max_tokens=available
                )
            except ValueError as exc:
                raise BudgetExceeded(
                    "MODEL_CONTEXT_LIMIT", "任务、目录与最小上下文超过输入预算"
                ) from exc
            input_tokens = self.planner.input_estimate(request, catalog, history)
            if input_tokens <= limit:
                break
            available -= input_tokens - limit + 32
        else:
            raise BudgetExceeded("MODEL_CONTEXT_LIMIT", "任务和目录已耗尽模型输入预算")
        context.budget.reserve_model(input_tokens, self.planner.output_reservation())
        self.planner.reset_usage()
        try:
            await context.emit("model_call", context.budget.snapshot().model_dump())
            return await self.planner.next_action(request, catalog, history)
        finally:
            context.budget.settle_model(self.planner.usage())
            await context.emit("model_usage", context.budget.snapshot().model_dump())

    async def _execute(self, request: TaskRequest, context: ExecutionContext) -> ToolResult:
        selected_workflow = request.workflow
        if (
            request.skill
            and request.skill not in {entry.name for entry in self.skills.list()}
            and request.skill in {entry.name for entry in self.workflows.list()}
        ):
            selected_workflow = request.skill
            await context.emit("legacy_workflow_selector", {"name": selected_workflow})
        if selected_workflow or request.tool:
            kind = "workflow" if selected_workflow else "tool"
            name = selected_workflow or request.tool or ""
            await context.emit("route_decision", {"kind": kind, "name": name, "source": "explicit"})
            context.budget.consume_turn()
            action = Action.model_validate(
                {"kind": kind, "name": name, "arguments": request.inputs}
            )
            result = await self._run_action(action, context)
            context.memory.observe(
                Action.model_validate(context.redactor.redact(action.model_dump())), result
            )
            return self.finalizer.finish(
                context.memory,
                context.budget,
                result,
                reason="completed" if result.ok else "failed",
            )

        if request.skill:
            result = await self.skill_runtime.activate(request.skill, context, explicit=True)
            if not result.ok:
                return self.finalizer.finish(
                    context.memory, context.budget, result, reason="failed"
                )
            if isinstance(self.planner, RulePlanner):
                return self.finalizer.failure(
                    context.memory,
                    context.budget,
                    Error(
                        code="MODEL_REQUIRED",
                        message="文档 Skill 已加载；执行指令需要配置模型决策器",
                    ),
                    reason="failed",
                )
        results: deque[dict[str, Any]] = deque(maxlen=context.memory.config.max_completed_entries)
        while True:
            try:
                action = await self._next_action(request, self.catalog(context), context)
            except PlanningError as exc:
                error = Error(code=exc.code, message=str(exc), retryable=exc.retryable)
                if (
                    isinstance(self.planner, RulePlanner)
                    or self.recovery.decide(error).kind == RecoveryKind.STOP
                ):
                    return self.finalizer.failure(
                        context.memory, context.budget, error, reason="model_failure"
                    )
                context.budget.consume_recovery()
                context.memory.recovery_hint = {
                    "error": error.model_dump(),
                    "instruction": self.recovery.decide(error).instruction,
                }
                await context.emit(
                    "recovery_decision",
                    {"kind": self.recovery.decide(error).kind, "error": error.model_dump()},
                )
                if exc.retryable:
                    await asyncio.sleep(
                        min(
                            (context.recovery_config or RecoveryConfig()).initial_delay_seconds,
                            context.budget.remaining_seconds(),
                        )
                    )
                continue
            await context.emit("route_decision", action.model_dump(mode="json"))
            if action.kind == "final":
                result = ToolResult(
                    ok=action.completed,
                    output={"answer": action.answer, "results": list(results)},
                    error=None
                    if action.completed
                    else Error(code="INCOMPLETE_TASK", message="模型声明任务尚未完成"),
                )
                return self.finalizer.finish(
                    context.memory,
                    context.budget,
                    result,
                    answer=action.answer,
                    reason="completed" if action.completed else "incomplete",
                )
            context.budget.consume_turn()
            result = await self._run_action(action, context)
            context.memory.observe(
                Action.model_validate(context.redactor.redact(action.model_dump())), result
            )
            if result.ok:
                context.memory.resolve_transient_issues()
                context.memory.resolve_issues(action.resolves, result)
            record = result.model_dump(mode="json", exclude={"report"})
            serialized = json.dumps(result.output, ensure_ascii=False)
            if len(serialized) > context.memory.config.observation_chars:
                record["output"] = {
                    "preview": serialized[: context.memory.config.observation_chars],
                    "evidence_id": result.evidence_id,
                    "truncated": True,
                }
            results.append(
                context.redactor.redact(
                    {"action": action.model_dump(mode="json"), "result": record}
                )
            )
            if isinstance(self.planner, RulePlanner) and not context.memory.active_skills:
                return self.finalizer.finish(
                    context.memory,
                    context.budget,
                    result,
                    reason="completed" if result.ok else "failed",
                )
            if isinstance(self.planner, RulePlanner) and context.memory.active_skills:
                return self.finalizer.failure(
                    context.memory,
                    context.budget,
                    Error(code="MODEL_REQUIRED", message="文档 Skill 的指令需要模型执行"),
                    reason="failed",
                )
            allow_repeated = False
            writable = False
            if action.kind == "tool":
                try:
                    config = context.registry.get(action.name or "").config
                    allow_repeated, writable = (
                        config.allow_repeated_results,
                        config.permission == "writable",
                    )
                except KeyError:
                    pass
            context.progress.observe(
                action.name or "", action.arguments, result, allow_repeated=allow_repeated
            )
            if context.progress.stalled:
                return self.finalizer.failure(
                    context.memory,
                    context.budget,
                    Error(code="NO_PROGRESS", message="连续多轮没有新增结果，已停止执行"),
                    reason="no_progress",
                )
            if not result.ok and result.error:
                decision = self.recovery.decide(result.error, writable=writable)
                await context.emit(
                    "recovery_decision",
                    {
                        "kind": decision.kind,
                        "instruction": decision.instruction,
                        "error": result.error.model_dump(),
                    },
                )
                if decision.kind == RecoveryKind.STOP:
                    return self.finalizer.finish(
                        context.memory, context.budget, result, reason="failed"
                    )
                context.budget.consume_recovery()
                context.memory.recovery_hint = {
                    "error": result.error.model_dump(),
                    "instruction": decision.instruction,
                }
                if decision.kind == RecoveryKind.RETRY:
                    await asyncio.sleep(
                        min(
                            (context.recovery_config or RecoveryConfig()).initial_delay_seconds,
                            context.budget.remaining_seconds(),
                        )
                    )
