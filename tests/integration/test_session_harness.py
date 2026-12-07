"""验证持久化会话的外部效果、审批续接、去重和执行中断语义。"""

import asyncio
from collections import deque

import pytest

from orbit.config.models import ToolConfig
from orbit.domain.harness import AgentDefinition, Generation, HarnessError, TurnLimits, TurnStatus
from orbit.domain.models import Action, ModelUsage, Principal, ToolResult
from orbit.sdk import Harness
from orbit.tools.base import Tool, ToolRegistry


class ScriptedModel:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        actions = self.responses.popleft()
        return Generation(actions=actions, usage=ModelUsage(input_tokens=10, output_tokens=10))

    async def close(self):
        pass


class FileTool(Tool):
    def __init__(self, path, *, block=False, ledger=None):
        super().__init__(
            ToolConfig(
                name="write_file",
                kind="builtin",
                description="写入测试文件",
                permission="writable",
                input_schema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                    "additionalProperties": False,
                },
            )
        )
        self.path, self.block, self.ledger = path, block, ledger
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.calls = 0

    async def execute(self, arguments):
        if self.ledger:
            state = await self.ledger()
            assert state.turn.queue[0].status == "started"
            assert state.turn.status == TurnStatus.EXECUTING
        self.calls += 1
        self.path.write_text(
            self.path.read_text(encoding="utf-8") + arguments["text"]
            if self.path.exists()
            else arguments["text"],
            encoding="utf-8",
        )
        self.started.set()
        if self.block:
            await self.release.wait()
        return ToolResult(ok=True, output={"written": arguments["text"]})


def final(text="完成"):
    return Action(kind="final", answer=text)


def write(text="一"):
    return Action(kind="tool", name="write_file", arguments={"text": text})


def make_harness(settings, model, tool=None):
    registry = ToolRegistry()
    if tool:
        registry.register(tool)
    return Harness(settings, model=model, registry=registry)


async def create_session(harness, *, tools=None, approvals="writes", limits=None, writes=True):
    agent = await harness.create_agent(
        Principal(name="alice", allow_writes=writes),
        AgentDefinition(
            name="writer-v1",
            instructions="按用户要求执行并核对结果",
            tools=tools or [],
            approvals=approvals,
            limits=limits or TurnLimits(),
        ),
    )
    return await agent.new_session()


async def test_approval_survives_restart_and_reply_is_idempotent(settings, tmp_path):
    path = tmp_path / "effect.txt"
    tool = FileTool(path)
    first = make_harness(settings, ScriptedModel([write()]), tool)
    await first.start()
    session = await create_session(first, tools=["write_file"])
    waiting = await session.run("写入一", submission_id="submit-1")
    assert waiting.turn.status == TurnStatus.WAITING
    assert not path.exists()
    interaction = waiting.interruptions[0]
    await first.stop()

    async with make_harness(settings, ScriptedModel([final()]), tool) as second:
        restored = await second.session(session.id, "alice")
        state = await restored.state()
        assert state.turn.status == TurnStatus.WAITING
        assert state.interactions[0].id == interaction.id
        assert await second.respond(
            session.id, "alice", waiting.turn.id, interaction.id, "reply-1", "allow_once"
        )
        finished = await second.wait(session.id, "alice", waiting.turn.id)
        assert finished.turn.status == TurnStatus.COMPLETED
        assert path.read_text(encoding="utf-8") == "一" and tool.calls == 1
        assert not await second.respond(
            session.id, "alice", waiting.turn.id, interaction.id, "reply-1", "allow_once"
        )
        with pytest.raises(HarnessError, match="相同控制"):
            await second.respond(
                session.id, "alice", waiting.turn.id, interaction.id, "reply-1", "deny"
            )
        events = await second.store.events(session.id, "alice", limit=100)
        assert [item.kind for item in events].count("tool_started") == 1
        assert [item.cursor for item in events] == list(range(1, len(events) + 1))


async def test_multi_turn_batch_submission_and_immutable_definition(settings, tmp_path):
    model = ScriptedModel([write("一"), write("二")], [final()], [final("第二轮")])
    tool = FileTool(tmp_path / "effect.txt")
    async with make_harness(settings, model, tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        tool.ledger = session.state
        result = await session.run("写两次", submission_id="submit-1")
        assert result.turn.status == TurnStatus.COMPLETED
        assert tool.path.read_text(encoding="utf-8") == "一二"
        replayed = await session.run("写两次", submission_id="submit-1")
        assert replayed.turn.id == result.turn.id and tool.calls == 2
        with pytest.raises(HarnessError, match="相同提交"):
            await session.run("改变内容", submission_id="submit-1")
        next_result = await session.run("继续", submission_id="submit-2")
        assert next_result.turn.final_output == "第二轮"
        assert any(item.get("text") == "写两次" for item in model.requests[-1].history)
        with pytest.raises(HarnessError, match="同名"):
            await harness.create_agent(
                Principal(name="alice"),
                AgentDefinition(name="writer-v1", instructions="变更后的定义"),
            )
        with pytest.raises(HarnessError, match="会话不存在"):
            await harness.session(session.id, "bob")


async def test_business_permission_cannot_be_granted_by_approval(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt")
    async with make_harness(settings, ScriptedModel([write()], [final()]), tool) as harness:
        session = await create_session(
            harness, tools=["write_file"], approvals="always", writes=False
        )
        await session.run("写文件")
        state = await session.state()
        outputs = [item.result for item in state.history if item.result]
        assert outputs[0].error.code == "PERMISSION_DENIED"
        assert not state.interactions and not tool.path.exists()


async def test_started_write_is_unknown_after_shutdown_and_never_replayed(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    first = make_harness(settings, ScriptedModel([write()]), tool)
    await first.start()
    session = await create_session(first, tools=["write_file"], approvals="never")
    turn, _ = await first.submit(session.id, "alice", "写文件", submission_id="submit-1")
    await asyncio.wait_for(tool.started.wait(), 2)
    await first.stop()
    replacement_model = ScriptedModel()
    async with make_harness(settings, replacement_model, tool) as second:
        restored = await second.store.get(session.id, "alice")
        assert restored.turn.id == turn.id and restored.turn.status == TurnStatus.INTERRUPTED
        assert restored.history[-1].result.error.code == "TOOL_OUTCOME_UNKNOWN"
        assert tool.path.read_text(encoding="utf-8") == "一" and tool.calls == 1
        assert replacement_model.requests == []
        replayed, created = await second.submit(
            session.id, "alice", "写文件", submission_id="submit-1"
        )
        assert not created and replayed.status == TurnStatus.INTERRUPTED


async def test_cancel_records_unknown_and_is_idempotent(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    async with make_harness(settings, ScriptedModel([write()]), tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        turn, _ = await harness.submit(session.id, "alice", "写文件", submission_id="submit-1")
        await asyncio.wait_for(tool.started.wait(), 2)
        assert await harness.cancel(session.id, "alice", turn.id, "cancel-1")
        assert not await harness.cancel(session.id, "alice", turn.id, "cancel-1")
        state = await session.state()
        assert state.turn.status == TurnStatus.CANCELLED
        assert state.history[-1].result.error.code == "TOOL_OUTCOME_UNKNOWN"
        assert tool.path.read_text(encoding="utf-8") == "一" and tool.calls == 1


async def test_cancel_observation_does_not_cancel_execution(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    async with make_harness(settings, ScriptedModel([write()], [final()]), tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        observer = asyncio.create_task(session.run("写文件", submission_id="submit-1"))
        await asyncio.wait_for(tool.started.wait(), 2)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        assert (await session.state()).turn.status == TurnStatus.EXECUTING
        tool.release.set()
        turn = (await session.state()).turn
        result = await harness.wait(session.id, "alice", turn.id)
        assert result.turn.status == TurnStatus.COMPLETED and tool.calls == 1


async def test_budget_reserves_tool_free_summary(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt")
    model = ScriptedModel([write()], [final("已写入，执行额度耗尽")])
    async with make_harness(settings, model, tool) as harness:
        session = await create_session(
            harness, tools=["write_file"], approvals="never", limits=TurnLimits(max_model_calls=1)
        )
        result = await session.run("写文件")
        assert result.turn.status == TurnStatus.FAILED
        assert result.turn.stop_reason == "model_call_limit"
        assert result.turn.final_output == "已写入，执行额度耗尽"
        assert model.requests[-1].summary_only and not model.requests[-1].catalog["tools"]
        assert model.requests[-1].max_output_tokens == 512


async def test_question_is_durable_and_requires_correct_response_kind(settings):
    model = ScriptedModel(
        [Action(kind="tool", name="ask_user", arguments={"question": "用哪一天？"})],
        [final("使用昨天")],
    )
    async with make_harness(settings, model) as harness:
        session = await create_session(harness)
        result = await session.run("查询指标")
        item = result.interruptions[0]
        assert item.kind == "question"
        with pytest.raises(HarnessError, match="非空回答"):
            await harness.respond(
                session.id, "alice", result.turn.id, item.id, "reply-1", "allow_once"
            )
        await harness.respond(
            session.id, "alice", result.turn.id, item.id, "reply-1", "answer", "昨天"
        )
        finished = await harness.wait(session.id, "alice", result.turn.id)
        assert finished.turn.status == TurnStatus.COMPLETED
        assert any(
            item.get("result", {}).get("output") == {"answer": "昨天"}
            for item in model.requests[-1].history
            if item.get("result")
        )


async def test_revoked_session_grant_requires_fresh_approval(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    model = ScriptedModel([write("一"), write("二")], [final()])
    async with make_harness(settings, model, tool) as harness:
        session = await create_session(harness, tools=["write_file"])
        waiting = await session.run("写两次")
        item = waiting.interruptions[0]
        await harness.respond(
            session.id, "alice", waiting.turn.id, item.id, "reply-1", "allow_session"
        )
        await asyncio.wait_for(tool.started.wait(), 2)
        grant = (await session.state()).grants[0]
        await harness.runtime.revoke(session.id, "alice", grant.id, "revoke-1")
        tool.release.set()
        next_wait = await harness.wait(session.id, "alice", waiting.turn.id)
        assert next_wait.turn.status == TurnStatus.WAITING and tool.calls == 1
        assert tool.path.read_text(encoding="utf-8") == "一"
        new_item = next_wait.interruptions[0]
        await harness.respond(session.id, "alice", waiting.turn.id, new_item.id, "reply-2", "deny")
        await harness.wait(session.id, "alice", waiting.turn.id)
        assert tool.calls == 1


async def test_simultaneous_submissions_share_receipt_and_reject_other_turn(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    async with make_harness(settings, ScriptedModel([write()], [final()]), tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        first, second = await asyncio.gather(
            harness.submit(session.id, "alice", "写入", submission_id="same"),
            harness.submit(session.id, "alice", "写入", submission_id="same"),
        )
        assert first[0].id == second[0].id and first[1] != second[1]
        await asyncio.wait_for(tool.started.wait(), 2)
        with pytest.raises(HarnessError, match="尚未结束"):
            await harness.submit(session.id, "alice", "别的轮次", submission_id="other")
        tool.release.set()
        result = await harness.wait(session.id, "alice", first[0].id)
        assert result.turn.status == TurnStatus.COMPLETED and tool.calls == 1
        await harness.cancel(session.id, "alice", result.turn.id, "late-cancel")
        assert (await session.state()).turn.status == TurnStatus.COMPLETED
