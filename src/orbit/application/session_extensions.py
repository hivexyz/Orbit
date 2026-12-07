"""计划、记忆、调度与子任务通过公开会话契约接入，共享宿主权限和账本。"""

from typing import TYPE_CHECKING, Any

from orbit.domain.harness import (
    TERMINAL_TURNS,
    HarnessError,
    HistoryItem,
    PlanStep,
    ScheduleRecord,
    SessionRecord,
    TurnStatus,
)
from orbit.domain.models import Action, ToolResult

if TYPE_CHECKING:
    from orbit.application.harness import Harness


def definition(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


class ExtensionService:
    def __init__(self, harness: "Harness") -> None:
        self.harness = harness

    async def reconcile(self, session_id: str, owner: str) -> None:
        session = await self.harness.store.get(session_id, owner)
        try:
            if session.parent_session_id:
                await self.child_finished(session_id, owner)
            if session.waiting_child_id:
                await self.child_finished(session.waiting_child_id, owner)
        except HarnessError as exc:
            if exc.code != "STALE_STATE":
                raise

    def definitions(self, session: SessionRecord) -> list[dict[str, Any]]:
        tools = []
        if session.agent.planning:
            tools.append(
                definition(
                    "update_plan",
                    "更新工作计划，计划不替代执行证据",
                    {
                        "steps": {
                            "type": "array",
                            "maxItems": 32,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "step": {"type": "string", "minLength": 1, "maxLength": 1000},
                                    "status": {"enum": ["pending", "in_progress", "completed"]},
                                },
                                "required": ["step", "status"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    ["steps"],
                )
            )
        if session.agent.memory:
            tools.extend(
                [
                    definition(
                        "save_memory",
                        "保存当前调用方与 Agent 的跨会话记忆",
                        {
                            "key": {"type": "string", "minLength": 1, "maxLength": 64},
                            "value": {"type": "string", "minLength": 1, "maxLength": 2000},
                        },
                        ["key", "value"],
                    ),
                    definition("read_memory", "读取当前调用方与 Agent 的记忆", {}, []),
                ]
            )
        if session.agent.scheduling:
            tools.extend(
                [
                    definition(
                        "schedule_task",
                        "创建带时区时间的持久化调度",
                        {
                            "text": {"type": "string", "minLength": 1, "maxLength": 8000},
                            "due_at": {"type": "string"},
                            "interval_seconds": {"type": "integer", "minimum": 60},
                            "max_runs": {"type": "integer", "minimum": 1, "maximum": 1000},
                        },
                        ["text", "due_at"],
                    ),
                    definition(
                        "cancel_schedule", "取消未来的调度执行", {"id": {"type": "string"}}, ["id"]
                    ),
                ]
            )
        if session.agent.subagents:
            tools.extend(
                [
                    definition(
                        "spawn_subagent",
                        "创建权限不扩张的子任务",
                        {
                            "agent": {"enum": session.agent.subagents},
                            "text": {"type": "string", "minLength": 1, "maxLength": 8000},
                        },
                        ["agent", "text"],
                    ),
                    definition(
                        "wait_subagent",
                        "等待子任务，停车释放执行槽",
                        {"session_id": {"type": "string"}},
                        ["session_id"],
                    ),
                ]
            )
        if session.agent.subagents or session.parent_session_id:
            tools.extend(
                [
                    definition(
                        "send_message",
                        "向关联会话发送消息",
                        {
                            "session_id": {"type": "string"},
                            "text": {"type": "string", "minLength": 1, "maxLength": 4000},
                        },
                        ["session_id", "text"],
                    ),
                    definition("read_messages", "读取关联会话发来的消息", {}, []),
                ]
            )
        return tools

    @staticmethod
    def permission(name: str) -> str:
        return "approval" if name == "schedule_task" else "readonly"

    async def execute(self, session: SessionRecord, action: Action, call_id: str) -> ToolResult:
        args, name = action.arguments, action.name
        if name == "update_plan":
            steps = [PlanStep.model_validate(item) for item in args["steps"]]
            if sum(step.status == "in_progress" for step in steps) > 1:
                raise HarnessError("INVALID_PLAN", "工作计划最多有一个进行中的步骤")
            session.plan = steps
            return ToolResult(ok=True, output={"steps": [step.model_dump() for step in steps]})
        if name == "save_memory":
            await self.harness.store.save_memory(
                session.owner, session.agent.name, args["key"], args["value"]
            )
            session.memories = await self.harness.store.memories(session.owner, session.agent.name)
            return ToolResult(ok=True, output={"saved": args["key"]})
        if name == "read_memory":
            return ToolResult(
                ok=True, output=await self.harness.store.memories(session.owner, session.agent.name)
            )
        if name == "schedule_task":
            if len(session.schedules) >= 32:
                raise HarnessError("SCHEDULE_LIMIT", "会话调度数量达到上限")
            schedule = ScheduleRecord.model_validate(args)
            session.schedules.append(schedule)
            return ToolResult(ok=True, output=schedule.model_dump(mode="json"))
        if name == "cancel_schedule":
            cancelled_schedule = next(
                (item for item in session.schedules if item.id == args["id"]), None
            )
            if cancelled_schedule is None:
                raise HarnessError("SCHEDULE_NOT_FOUND", "调度不存在")
            cancelled_schedule.enabled = False
            return ToolResult(ok=True, output={"cancelled": cancelled_schedule.id})
        if name == "spawn_subagent":
            child = await self.harness.store.agent_definition(session.owner, args["agent"])
            if (
                set(child.tools) - set(session.agent.tools)
                or set(child.skills) - set(session.agent.skills)
                or session.agent.approvals == "always"
                and child.approvals != "always"
                or session.agent.approvals == "writes"
                and child.approvals == "never"
            ):
                raise HarnessError(
                    "CHILD_POLICY_ESCALATION", "子 Agent 的能力或审批策略超出父 Agent"
                )
            assert session.turn is not None
            created, reference = await self.harness.store.create_child(
                session.id, session.owner, session.turn.id, call_id, child, args["text"]
            )
            self.harness._schedule(created.id, created.owner, reference.turn_id)
            return ToolResult(ok=True, output=reference.model_dump(mode="json"))
        if name == "wait_subagent":
            wait_reference = next(
                (item for item in session.children if item.session_id == args["session_id"]), None
            )
            if wait_reference is None:
                raise HarnessError("CHILD_NOT_FOUND", "这个子会话不属于当前 Agent")
            child_turn = await self.harness.store.get_turn(
                wait_reference.session_id, session.owner, wait_reference.turn_id
            )
            if child_turn.status in TERMINAL_TURNS:
                return ToolResult(
                    ok=True,
                    output={
                        "session_id": wait_reference.session_id,
                        "turn": child_turn.model_dump(mode="json"),
                    },
                )
            return ToolResult(ok=True, output={"waiting_for_child": wait_reference.session_id})
        if name == "send_message":
            await self.harness.store.send_message(
                session, args["session_id"], call_id, args["text"]
            )
            return ToolResult(ok=True, output={"delivered": True})
        if name == "read_messages":
            return ToolResult(
                ok=True,
                output={
                    "messages": [
                        item.text
                        for item in session.history
                        if item.kind == "notice" and item.text and item.text.startswith("message:")
                    ][-32:]
                },
            )
        raise HarnessError("UNSUPPORTED_ACTION", "扩展工具不存在")

    async def child_finished(self, child_id: str, owner: str) -> None:
        child = await self.harness.store.get(child_id, owner)
        if not child.parent_session_id:
            return
        parent = await self.harness.store.get(child.parent_session_id, owner)
        turn = parent.turn
        if not turn or turn.status != TurnStatus.WAITING_CHILDREN:
            return
        # 只续接明确等待的子会话，其他子任务的结束不能提前唤醒。
        if parent.waiting_child_id != child_id:
            return
        reference = next(
            (
                value
                for value in parent.children
                if value.session_id == child_id and value.parent_turn_id == turn.id
            ),
            None,
        )
        if reference is None:
            return
        child_turn = await self.harness.store.get_turn(child.id, owner, reference.turn_id)
        if child_turn.status not in TERMINAL_TURNS:
            return
        parent.history.append(
            HistoryItem(
                turn_id=turn.id, kind="notice", text="child_result:" + child_turn.model_dump_json()
            )
        )
        turn.status = TurnStatus.QUEUED
        turn.stop_reason = None if child_turn.status == TurnStatus.COMPLETED else "child_failed"
        parent.waiting_child_id = None
        await self.harness.store.save(parent, "child_finished", {"child_session_id": child_id})
        if turn.status == TurnStatus.QUEUED and self.harness._ready:
            self.harness._schedule(parent.id, owner, turn.id, force=True)
