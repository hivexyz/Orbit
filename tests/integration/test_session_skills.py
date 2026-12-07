"""真实 Skill 脚本、回调身份与历史压缩的集成验证。"""

import json

from orbit.config.models import ToolConfig
from orbit.domain.harness import AgentDefinition, Generation, TurnStatus
from orbit.domain.models import Action, ModelUsage, Principal
from orbit.sdk import Harness
from tests.integration.test_session_harness import ScriptedModel, final


async def test_session_loads_standard_skill_and_runs_real_registered_script(settings):
    model = ScriptedModel(
        [Action(kind="tool", name="load_skill", arguments={"name": "metric-brief"})],
        [
            Action(
                kind="tool",
                name="run_skill_script",
                arguments={
                    "name": "metric-brief",
                    "path": "scripts/read_metrics.py",
                    "arguments": {"path": "examples/data/metrics.csv"},
                },
            )
        ],
        [final("读取完成")],
    )
    async with Harness(settings, model=model) as harness:
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(
                name="metrics-v1",
                instructions="读取指标并核对原始数据",
                tools=["metric_query"],
                skills=["metric-brief"],
            ),
        )
        session = await agent.new_session()
        result = await session.run("读取指标")
        assert result.turn.status == TurnStatus.COMPLETED
        state = await session.state()
        rows = [
            item.result.output["rows"]
            for item in state.history
            if item.result and isinstance(item.result.output, dict) and "rows" in item.result.output
        ][0]
        assert len(rows) == 3
        assert "scripts/read_metrics.py" in state.loaded_skills["metric-brief"]["resource_digests"]
        assert (
            "scripts/read_metrics.py"
            in model.requests[1].history[0]["active_skills"][0]["instructions"]
        )
        assert model.requests[0].history[0]["active_skills"] == []


async def test_callback_progress_identity_and_raw_output_survive_context_preview(settings):
    calls = []

    async def read_data(arguments, context):
        calls.append(context)
        await context.progress("正在读取", {"rows": 1})
        return {"content": "原始内容" * 2000}

    model = ScriptedModel([Action(kind="tool", name="read_data")], [final("读取完成")])
    async with Harness(settings, model=model) as harness:
        harness.register_tool(
            ToolConfig(name="read_data", kind="builtin", description="读取数据"), read_data
        )
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(
                name="reader-v1",
                instructions="读取并核对数据",
                tools=["read_data"],
            ),
        )
        session = await agent.new_session()
        result = await session.run("读取数据")
        assert result.turn.status == TurnStatus.COMPLETED
        state = await session.state()
        output = next(item for item in state.history if item.kind == "tool")
        assert output.result.output["content"] == "原始内容" * 2000
        view = next(item for item in model.requests[-1].history if item.get("kind") == "tool")
        assert view["result"]["output"]["truncated"]
        assert calls[0].session_id == session.id and calls[0].turn_id == result.turn.id
        assert calls[0].call_id == output.call_id
        progress = [
            event
            for event in await harness.store.events(session.id, "alice")
            if event.kind == "tool_progress"
        ]
        assert progress[0].data["call_id"] == calls[0].call_id
        raw = await harness.store.history(session.id, "alice", output.sequence - 1, 1)
        assert raw[0].result.output == output.result.output


async def test_skill_resource_changes_are_rejected_before_read(settings, tmp_path):
    directory = tmp_path / "skills" / "test-skill"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: 资源验证\n---\n读取 data.txt\n", encoding="utf-8"
    )
    resource = directory / "data.txt"
    resource.write_text("原始内容", encoding="utf-8")
    settings.skills.directories = [str(directory.parent)]

    class ChangingModel:
        def __init__(self):
            self.calls = 0

        async def generate(self, request):
            self.calls += 1
            if self.calls == 1:
                actions = [Action(kind="skill", name="test-skill")]
            elif self.calls == 2:
                resource.write_text("修改后的内容", encoding="utf-8")
                actions = [
                    Action(kind="skill_resource", name="test-skill", arguments={"path": "data.txt"})
                ]
            else:
                actions = [
                    final(
                        "资源发生变化",
                    )
                ]
            return Generation(actions=actions, usage=ModelUsage(input_tokens=10, output_tokens=10))

        async def close(self):
            pass

    async with Harness(settings, model=ChangingModel()) as harness:
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(
                name="skill-reader",
                instructions="读取资源",
                skills=["test-skill"],
            ),
        )
        session = await agent.new_session()
        await session.run("读取")
        state = await session.state()
        results = [item.result for item in state.history if item.result]
        assert results[-1].error.code == "SKILL_RESOURCE_CHANGED"
        assert "修改后的内容" not in json.dumps(
            [item.model_dump() for item in state.history], ensure_ascii=False
        )


async def test_explicit_only_skill_can_be_activated_and_disabled_by_owner(settings, tmp_path):
    directory = tmp_path / "skills" / "explicit-skill"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: explicit-skill\ndescription: 显式技能\n"
        "disable-model-invocation: true\n---\n按显式要求工作\n",
        encoding="utf-8",
    )
    settings.skills.directories = [str(directory.parent)]
    model = ScriptedModel([final("完成")])
    async with Harness(settings, model=model) as harness:
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(name="explicit-agent", instructions="执行", skills=["explicit-skill"]),
        )
        session = await agent.new_session()
        assert not harness.runtime.dispatcher.catalog(
            await session.state(), Principal(name="alice")
        )["skills"]
        assert await harness.activate_skill(session.id, "alice", "explicit-skill", "activate-1")
        assert not await harness.activate_skill(session.id, "alice", "explicit-skill", "activate-1")
        result = await session.run("执行技能")
        assert result.turn.status == TurnStatus.COMPLETED
        assert model.requests[0].history[0]["active_skills"][0]["instructions"] == "按显式要求工作"
        await harness.deactivate_skill(session.id, "alice", "explicit-skill", "deactivate-1")
        assert not (await session.state()).loaded_skills
        assert "explicit-skill" in (await session.state()).disabled_skills


async def test_context_compaction_preserves_raw_conversation_history(settings):
    settings.runtime.memory.max_context_tokens = 8000
    model = ScriptedModel(*[[final("回答" + "x" * 1000)] for _ in range(10)])
    async with Harness(settings, model=model) as harness:
        agent = await harness.create_agent(
            Principal(name="alice"), AgentDefinition(name="history", instructions="保持对话")
        )
        session = await agent.new_session()
        for index in range(10):
            result = await session.run(f"第{index}轮" + "x" * 1000)
            assert result.turn.status == TurnStatus.COMPLETED
        state = await session.state()
        assert state.compacted_through > 0 and state.summary
        assert len([item for item in state.history if item.kind == "user"]) == 10
        assert state.history[0].text.endswith("x" * 1000)
        assert json.loads(state.summary)
