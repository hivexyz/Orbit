"""验证计划/记忆持久化、调度去重和单执行槽下的子任务协作。"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from orbit.domain.harness import AgentDefinition, Generation, HarnessError, TurnLimits, TurnStatus
from orbit.domain.models import Action, ModelUsage, Principal
from orbit.sdk import Harness
from tests.integration.test_session_harness import (
    FileTool,
    ScriptedModel,
    final,
    make_harness,
    write,
)


async def test_plan_and_memory_survive_new_session_and_restart(settings):
    model = ScriptedModel(
        [
            Action(
                kind="tool",
                name="update_plan",
                arguments={"steps": [{"step": "读取指标", "status": "in_progress"}]},
            )
        ],
        [
            Action(
                kind="tool",
                name="save_memory",
                arguments={"key": "report_language", "value": "中文"},
            )
        ],
        [final()],
    )
    definition = AgentDefinition(
        name="memory-agent", instructions="按计划工作", planning=True, memory=True
    )
    async with Harness(settings, model=model) as harness:
        agent = await harness.create_agent(Principal(name="alice"), definition)
        session = await agent.new_session()
        result = await session.run("记住报告语言")
        assert result.turn.status == TurnStatus.COMPLETED
        assert (await session.state()).plan[0].status == "in_progress"
    async with Harness(settings, model=ScriptedModel([final()])) as harness:
        agent = await harness.create_agent(Principal(name="alice"), definition)
        new_session = await agent.new_session()
        assert (await new_session.state()).memories == {"report_language": "中文"}
        other = await harness.create_agent(Principal(name="bob"), definition)
        assert (await (await other.new_session()).state()).memories == {}


async def test_one_shot_schedule_runs_real_tool_once_across_restart(settings, tmp_path):
    tool = FileTool(tmp_path / "scheduled.txt")
    due = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    model = ScriptedModel(
        [Action(kind="tool", name="schedule_task", arguments={"text": "定时写入", "due_at": due})],
        [final("调度已创建")],
        [write()],
        [final("定时任务完成")],
    )
    async with make_harness(settings, model, tool) as harness:
        agent = await harness.create_agent(
            Principal(name="alice", allow_writes=True),
            AgentDefinition(
                name="scheduled-agent",
                instructions="按用户要求调度",
                tools=["write_file"],
                scheduling=True,
                approvals="never",
            ),
        )
        session = await agent.new_session()
        await session.run("创建一次调度")
        await asyncio.wait_for(tool.started.wait(), 2)
        state = await session.state()
        await harness.wait(session.id, "alice", state.turn.id)
        assert tool.path.read_text(encoding="utf-8") == "一" and tool.calls == 1
        assert not (await session.state()).schedules[0].enabled
    replacement = ScriptedModel()
    async with make_harness(settings, replacement, tool) as harness:
        restored = await harness.session(session.id, "alice")
        assert (await restored.state()).schedules[0].runs == 1
        assert await harness.store.claim_schedules() == []
        assert replacement.requests == [] and tool.calls == 1


async def test_parent_wait_releases_single_execution_slot(settings, tmp_path):
    settings.runtime.concurrency = 1
    tool = FileTool(tmp_path / "child.txt")

    class FamilyModel:
        def __init__(self):
            self.child_calls = 0

        async def generate(self, request):
            if request.instructions == "child":
                self.child_calls += 1
                actions = [write()] if self.child_calls == 1 else [final("子任务完成")]
            else:
                outputs = [
                    item["result"]["output"] for item in request.history if item.get("result")
                ]
                child = next(
                    (item for item in outputs if isinstance(item, dict) and "session_id" in item),
                    None,
                )
                if child is None:
                    actions = [
                        Action(
                            kind="tool",
                            name="spawn_subagent",
                            arguments={"agent": "child-v1", "text": "写入一"},
                        )
                    ]
                elif not any(
                    item.get("text", "").startswith("child_result:")
                    for item in request.history
                    if item.get("text")
                ) and not any(isinstance(item, dict) and "turn" in item for item in outputs):
                    actions = [
                        Action(
                            kind="tool",
                            name="wait_subagent",
                            arguments={"session_id": child["session_id"]},
                        )
                    ]
                else:
                    actions = [final("父任务完成")]
            return Generation(actions=actions, usage=ModelUsage(input_tokens=10, output_tokens=10))

        async def close(self):
            pass

    async with make_harness(settings, FamilyModel(), tool) as harness:
        principal = Principal(name="alice", allow_writes=True)
        await harness.create_agent(
            principal,
            AgentDefinition(
                name="child-v1", instructions="child", tools=["write_file"], approvals="never"
            ),
        )
        parent = await harness.create_agent(
            principal,
            AgentDefinition(
                name="parent-v1",
                instructions="parent",
                tools=["write_file"],
                approvals="never",
                subagents=["child-v1"],
            ),
        )
        session = await parent.new_session()
        result = await asyncio.wait_for(session.run("委派写入"), 3)
        assert (
            result.turn.status == TurnStatus.COMPLETED and result.turn.final_output == "父任务完成"
        )
        assert tool.path.read_text(encoding="utf-8") == "一" and tool.calls == 1
        state = await session.state()
        child = await harness.store.get(state.children[0].session_id, "alice")
        assert child.parent_session_id == session.id and child.depth == 1
        assert not child.grants


async def test_child_tool_scope_cannot_expand_parent_capability(settings, tmp_path):
    tool = FileTool(tmp_path / "forbidden.txt")
    model = ScriptedModel(
        [
            Action(
                kind="tool", name="spawn_subagent", arguments={"agent": "child-v1", "text": "写入"}
            )
        ],
        [final("无法委派")],
    )
    async with make_harness(settings, model, tool) as harness:
        principal = Principal(name="alice", allow_writes=True)
        await harness.create_agent(
            principal, AgentDefinition(name="child-v1", instructions="child", tools=["write_file"])
        )
        parent = await harness.create_agent(
            principal,
            AgentDefinition(name="parent-v1", instructions="parent", subagents=["child-v1"]),
        )
        session = await parent.new_session()
        await session.run("委派")
        state = await session.state()
        assert not state.children and not tool.path.exists()
        assert (
            next(item.result.error.code for item in state.history if item.result)
            == "CHILD_POLICY_ESCALATION"
        )


async def test_nested_question_routes_to_leaf_without_holding_execution_slot(settings):
    settings.runtime.concurrency = 1

    class NestedModel:
        async def generate(self, request):
            outputs = [item["result"]["output"] for item in request.history if item.get("result")]
            if request.instructions == "leaf":
                actions = (
                    [final("叶子完成")]
                    if any(isinstance(value, dict) and "answer" in value for value in outputs)
                    else [
                        Action(kind="tool", name="ask_user", arguments={"question": "确认日期？"})
                    ]
                )
            else:
                child = next(
                    (
                        value
                        for value in outputs
                        if isinstance(value, dict) and "session_id" in value
                    ),
                    None,
                )
                completed = any(
                    item.get("text", "").startswith("child_result:")
                    for item in request.history
                    if item.get("text")
                ) or any(isinstance(value, dict) and "turn" in value for value in outputs)
                target = "middle" if request.instructions == "root" else "leaf"
                actions = (
                    [
                        Action(
                            kind="tool",
                            name="spawn_subagent",
                            arguments={"agent": target, "text": "处理子任务"},
                        )
                    ]
                    if child is None
                    else [final("完成")]
                    if completed
                    else [
                        Action(
                            kind="tool",
                            name="wait_subagent",
                            arguments={"session_id": child["session_id"]},
                        )
                    ]
                )
            return Generation(actions=actions, usage=ModelUsage(input_tokens=10, output_tokens=10))

        async def close(self):
            pass

    async with make_harness(settings, NestedModel()) as harness:
        principal = Principal(name="alice")
        await harness.create_agent(principal, AgentDefinition(name="leaf", instructions="leaf"))
        await harness.create_agent(
            principal, AgentDefinition(name="middle", instructions="middle", subagents=["leaf"])
        )
        agent = await harness.create_agent(
            principal, AgentDefinition(name="root", instructions="root", subagents=["middle"])
        )
        session = await agent.new_session()
        result = await asyncio.wait_for(session.run("开始"), 3)
        assert result.turn.status == TurnStatus.WAITING_CHILDREN
        assert len(result.interruptions) == 1
        question = result.interruptions[0]
        assert question.session_id != session.id
        await harness.respond(
            question.session_id,
            "alice",
            question.turn_id,
            question.id,
            "reply-leaf",
            "answer",
            "昨天",
        )
        assert (
            await asyncio.wait_for(harness.wait(session.id, "alice", result.turn.id), 3)
        ).turn.status == TurnStatus.COMPLETED


async def test_family_budget_cannot_be_bypassed_by_child_agents(settings, tmp_path):
    settings.runtime.concurrency = 1
    tool = FileTool(tmp_path / "family.txt")
    calls = []

    class LimitedModel:
        async def generate(self, request):
            calls.append(request)
            if request.summary_only:
                actions = [final("共享预算耗尽，保留已完成结果")]
            elif request.instructions == "leaf":
                actions = [write()]
            else:
                children = [
                    item["result"]["output"]
                    for item in request.history
                    if item.get("result")
                    and isinstance(item["result"].get("output"), dict)
                    and "session_id" in item["result"]["output"]
                ]
                actions = (
                    [
                        Action(
                            kind="tool",
                            name="wait_subagent",
                            arguments={"session_id": children[0]["session_id"]},
                        )
                    ]
                    if children
                    else [
                        Action(
                            kind="tool",
                            name="spawn_subagent",
                            arguments={"agent": "leaf", "text": "写入"},
                        )
                    ]
                )
            return Generation(actions=actions, usage=ModelUsage(input_tokens=10, output_tokens=10))

        async def close(self):
            pass

    async with make_harness(settings, LimitedModel(), tool) as harness:
        principal = Principal(name="alice", allow_writes=True)
        await harness.create_agent(
            principal,
            AgentDefinition(
                name="leaf", instructions="leaf", tools=["write_file"], approvals="never"
            ),
        )
        agent = await harness.create_agent(
            principal,
            AgentDefinition(
                name="limited-root",
                instructions="root",
                tools=["write_file"],
                approvals="never",
                subagents=["leaf"],
                limits=TurnLimits(max_model_calls=3),
            ),
        )
        session = await agent.new_session()
        result = await asyncio.wait_for(session.run("委派"), 3)
        assert result.turn.status == TurnStatus.FAILED
        _, usage = await harness.store.family_budget(await session.state())
        assert (
            usage.model_calls == 3 and usage.summary_started and usage.reserved_output_tokens == 0
        )
        assert len(calls) == 4 and calls[-1].summary_only
        assert tool.calls == 1 and tool.path.read_text(encoding="utf-8") == "一"


async def test_repeated_schedule_pauses_after_unknown_write(settings, tmp_path):
    tool = FileTool(tmp_path / "scheduled.txt", block=True)
    first = make_harness(settings, ScriptedModel([write()]), tool)
    await first.start()
    agent = await first.create_agent(
        Principal(name="alice", allow_writes=True),
        AgentDefinition(
            name="repeat-schedule",
            instructions="执行",
            tools=["write_file"],
            scheduling=True,
            approvals="never",
        ),
    )
    session = await agent.new_session()
    await first.schedule(
        session.id,
        "alice",
        "定时写入",
        (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
        "schedule",
        interval_seconds=60,
        max_runs=2,
    )
    await asyncio.wait_for(tool.started.wait(), 2)
    await first.stop()
    replacement = ScriptedModel()
    async with make_harness(settings, replacement, tool) as harness:
        assert await harness.store.claim_schedules(datetime.now(UTC) + timedelta(minutes=2)) == []
        restored = await harness.store.get(session.id, "alice")
        assert not restored.schedules[0].enabled
        assert restored.schedules[0].pause_reason == "previous_run_not_completed"
        assert tool.calls == 1 and tool.path.read_text(encoding="utf-8") == "一"
        assert not replacement.requests


async def test_related_agent_messages_survive_restart_and_reject_unrelated_session(settings):
    class MessagingModel:
        async def generate(self, request):
            outputs = [item["result"]["output"] for item in request.history if item.get("result")]
            if request.instructions == "sender":
                actions = (
                    [final("发送完成")]
                    if any(isinstance(value, dict) and value.get("delivered") for value in outputs)
                    else [
                        Action(
                            kind="tool",
                            name="send_message",
                            arguments={
                                "session_id": request.history[0]["parent_session_id"],
                                "text": "检索结果已准备",
                            },
                        )
                    ]
                )
            else:
                child = next(
                    (
                        value
                        for value in outputs
                        if isinstance(value, dict) and "session_id" in value
                    ),
                    None,
                )
                completed = any(
                    item.get("text", "").startswith("child_result:")
                    for item in request.history
                    if item.get("text")
                ) or any(isinstance(value, dict) and "turn" in value for value in outputs)
                actions = (
                    [
                        Action(
                            kind="tool",
                            name="spawn_subagent",
                            arguments={"agent": "sender", "text": "发送消息"},
                        )
                    ]
                    if child is None
                    else [final("接收完成")]
                    if completed
                    else [
                        Action(
                            kind="tool",
                            name="wait_subagent",
                            arguments={"session_id": child["session_id"]},
                        )
                    ]
                )
            return Generation(actions=actions, usage=ModelUsage(input_tokens=10, output_tokens=10))

        async def close(self):
            pass

    async with make_harness(settings, MessagingModel()) as harness:
        principal = Principal(name="alice")
        await harness.create_agent(principal, AgentDefinition(name="sender", instructions="sender"))
        parent = await harness.create_agent(
            principal,
            AgentDefinition(name="receiver", instructions="receiver", subagents=["sender"]),
        )
        session = await parent.new_session()
        result = await asyncio.wait_for(session.run("交换消息"), 3)
        state = await session.state()
        child_states = [
            await harness.store.get(child.session_id, "alice") for child in state.children
        ]
        assert result.turn.status == TurnStatus.COMPLETED, (
            result.turn.stop_reason,
            [
                (
                    child.turn.stop_reason,
                    [
                        (
                            item.text,
                            item.result.error.code if item.result and item.result.error else None,
                        )
                        for item in child.history
                    ],
                )
                for child in child_states
            ],
            [
                (item.text, item.result.error.code if item.result and item.result.error else None)
                for item in state.history
            ],
        )
        state = await session.state()
        assert any(
            item.text and item.text.startswith("message:") and "检索结果已准备" in item.text
            for item in state.history
        )
        unrelated = await (
            await harness.create_agent(
                principal, AgentDefinition(name="unrelated", instructions="独立")
            )
        ).new_session()
        sender = await harness.store.get(state.children[0].session_id, "alice")
        with pytest.raises(HarnessError, match="子任务关系"):
            await harness.store.send_message(sender, unrelated.id, "unrelated-call", "不能投递")
    async with make_harness(settings, ScriptedModel()) as harness:
        restored = await harness.store.get(session.id, "alice")
        assert any(item.text and "检索结果已准备" in item.text for item in restored.history)
