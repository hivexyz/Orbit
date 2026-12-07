from orbit.agent.engine import Agent
from orbit.config.models import MemoryConfig, ToolConfig
from orbit.domain.models import Action, Principal, TaskRequest, ToolResult
from orbit.workflows.registry import WorkflowRegistry
from tests.support.planners import ScriptPlanner
from tests.support.tools import StubTool


async def test_repeated_write_action_executes_only_once(make_context):
    tool = StubTool(
        ToolConfig(name="sample", kind="builtin", description="写入", permission="writable")
    )
    context = make_context(tool, Principal(name="writer", allow_writes=True))
    assert (await context.call_tool("sample", {})).ok
    second = await context.call_tool("sample", {})
    assert not second.ok
    assert second.error.code == "WRITE_ALREADY_ATTEMPTED"
    assert len(tool.calls) == 1


async def test_prompt_budget_includes_task_and_catalog_and_can_trim_history(make_context):
    planner = ScriptPlanner([Action(kind="final", answer="已完成")])
    context = make_context(
        memory_config=MemoryConfig(max_context_tokens=2000, observation_chars=1500)
    )
    for index in range(10):
        context.memory.observe(
            Action(kind="tool", name=f"query_{index}"),
            ToolResult(ok=True, output={"text": "x" * 1500}),
        )
    request = TaskRequest(task="任务描述" * 30)
    agent = Agent(planner, WorkflowRegistry())
    action = await agent._next_action(request, {"tools": [], "skills": []}, context)
    assert action.kind == "final"
    assert context.budget.snapshot().model_calls == 1
    assert context.memory.completed_total == 10
