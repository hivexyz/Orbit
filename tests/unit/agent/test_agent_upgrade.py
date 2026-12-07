from orbit.agent.engine import Agent
from orbit.config.models import BudgetConfig, RecoveryConfig, ToolConfig
from orbit.domain.models import Action, TaskRequest
from orbit.workflows.base import Workflow
from orbit.workflows.registry import WorkflowRegistry
from tests.support.planners import ScriptPlanner
from tests.support.tools import StubTool


async def test_no_progress_stops_repeated_cached_actions(make_context):
    tool = StubTool(
        ToolConfig(
            name="sample", kind="builtin", description="查询", idempotent=True, cache_ttl_seconds=60
        )
    )
    context = make_context(tool, recovery_config=RecoveryConfig(max_no_progress_turns=2))
    agent = Agent(
        ScriptPlanner([Action(kind="tool", name="sample") for _ in range(3)]), WorkflowRegistry()
    )
    result = await agent.execute(TaskRequest(task="查询"), context)
    assert result.error.code == "NO_PROGRESS"
    assert result.report.termination_reason == "no_progress"
    assert result.report.usage.turns == 3
    assert result.report.usage.tool_calls == 1
    assert len(tool.calls) == 1


async def test_polling_can_repeat_results_within_explicit_budget(make_context):
    tool = StubTool(
        ToolConfig(name="sample", kind="builtin", description="轮询", allow_repeated_results=True)
    )
    actions = [Action(kind="tool", name="sample") for _ in range(3)] + [
        Action(kind="final", answer="已完成")
    ]
    context = make_context(
        tool,
        budget_config=BudgetConfig(max_turns=3, max_model_calls=4, max_tool_calls=3),
        recovery_config=RecoveryConfig(max_no_progress_turns=2),
    )
    result = await Agent(ScriptPlanner(actions), WorkflowRegistry()).execute(
        TaskRequest(task="轮询"), context
    )
    assert result.report.completed
    assert result.report.usage.tool_calls == 3
    assert result.report.usage.model_calls == 4


async def test_valid_action_can_repair_an_invalid_parameter(make_context):
    tool = StubTool()
    actions = [
        Action(kind="tool", name="sample", arguments={"unexpected": True}),
        Action(kind="tool", name="sample"),
        Action(kind="final", answer="已完成"),
    ]
    context = make_context(tool)
    result = await Agent(ScriptPlanner(actions), WorkflowRegistry()).execute(
        TaskRequest(task="查询"), context
    )
    assert result.report.completed
    assert result.report.usage.recovery_attempts == 1
    assert len(tool.calls) == 1


async def test_budget_exhaustion_keeps_successful_evidence(make_context):
    tool = StubTool()
    context = make_context(
        tool, budget_config=BudgetConfig(max_turns=1, max_model_calls=2, max_tool_calls=1)
    )
    actions = [Action(kind="tool", name="sample"), Action(kind="tool", name="sample")]
    result = await Agent(ScriptPlanner(actions), WorkflowRegistry()).execute(
        TaskRequest(task="查询"), context
    )
    assert result.error.code == "TURN_LIMIT"
    assert result.report.termination_reason == "budget_exhausted"
    assert result.report.completed_steps_total == 1
    assert len(result.report.evidence) == 1


async def test_model_can_explicitly_deliver_incomplete_result(make_context):
    result = await Agent(
        ScriptPlanner([Action(kind="final", answer="还缺少数据", completed=False)]),
        WorkflowRegistry(),
    ).execute(TaskRequest(task="查询"), make_context())
    assert not result.ok
    assert result.report.termination_reason == "incomplete"
    assert result.report.answer == "还缺少数据"


async def test_skill_retains_evidence_links_when_tool_result_is_cached(make_context):
    class CachedSkill(Workflow):
        name = "cached_skill"
        description = "读取缓存结果"
        input_schema = {"type": "object"}
        required_tools = ("sample",)

        async def run(self, context, arguments):
            return await context.call_tool("sample", {})

    tool = StubTool(
        ToolConfig(
            name="sample", kind="builtin", description="查询", idempotent=True, cache_ttl_seconds=60
        )
    )
    context = make_context(tool)
    skills = WorkflowRegistry()
    skills.register(CachedSkill())
    agent = Agent(ScriptPlanner([]), skills)
    first = await agent.run_workflow(context, "cached_skill", {})
    second = await agent.run_workflow(context, "cached_skill", {})
    assert second.evidence_ids == first.evidence_ids
    assert len(second.evidence_ids) == 1
    assert len(tool.calls) == 1
