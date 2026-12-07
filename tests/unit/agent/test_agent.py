import json

import httpx
import pytest

from orbit.agent.engine import Agent
from orbit.config.models import PlannerConfig
from orbit.domain.models import Action, Principal, TaskRequest, ToolResult
from orbit.llm.base import PlanningError
from orbit.llm.openai import OpenAIPlanner
from orbit.llm.rules import RulePlanner
from orbit.workflows.builtins import VersionBriefWorkflow
from orbit.workflows.registry import WorkflowRegistry
from tests.support.planners import ScriptPlanner
from tests.support.tools import StubTool


async def test_agent_preserves_success_at_last_tool_budget(make_context):
    tool = StubTool()
    context = make_context(tool, max_steps=1)
    agent = Agent(
        ScriptPlanner(
            [
                Action(kind="tool", name="sample"),
                Action(kind="final", answer="已完成查询"),
            ]
        ),
        WorkflowRegistry(),
    )
    result = await agent.execute(TaskRequest(task="查询"), context)
    assert result.ok is True
    assert result.output["results"][0]["result"]["output"] == {"value": 42}
    assert len(tool.calls) == 1


async def test_agent_final_cannot_hide_failed_tool(make_context):
    tool = StubTool(results=[ToolResult.failure("NOT_FOUND", "数据不存在")])
    agent = Agent(
        ScriptPlanner(
            [
                Action(kind="tool", name="sample"),
                Action(kind="final", answer="任务成功"),
            ]
        ),
        WorkflowRegistry(),
    )
    result = await agent.execute(TaskRequest(task="查询"), make_context(tool))
    assert result.ok is False
    assert result.error.code == "NOT_FOUND"


async def test_agent_supports_explicit_tool_without_model(make_context):
    tool = StubTool()
    agent = Agent(ScriptPlanner([]), WorkflowRegistry())
    result = await agent.execute(TaskRequest(task="查询", tool="sample"), make_context(tool))
    assert result.output == {"value": 42}


async def test_agent_rejects_unavailable_skill(make_context):
    skills = WorkflowRegistry()
    skills.register(VersionBriefWorkflow())
    agent = Agent(ScriptPlanner([]), skills)
    result = await agent.execute(TaskRequest(task="版本", skill="version_brief"), make_context())
    assert result.error.code == "SKILL_UNAVAILABLE"


async def test_rule_planner_rejects_ambiguous_routes():
    planner = RulePlanner(PlannerConfig(routes={"first": ["查询"], "second": ["查询"]}))
    with pytest.raises(PlanningError, match="唯一"):
        await planner.next_action(
            TaskRequest(task="查询"), {"skills": [{"name": "first"}, {"name": "second"}]}, []
        )


def test_agent_catalog_filters_tools_by_principal(make_context):
    agent = Agent(ScriptPlanner([]), WorkflowRegistry())
    context = make_context(StubTool(), Principal(name="limited", allowed_tools=[]))
    assert agent.catalog(context) == {"tools": [], "skills": [], "workflows": []}


async def test_openai_planner_uses_structured_http_action():
    calls = []

    def respond(request):
        calls.append(request)
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        assert body["response_format"] == {"type": "json_object"}
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"kind": "final", "answer": "完成"}),
                        }
                    }
                ]
            },
        )

    planner = OpenAIPlanner(PlannerConfig(), "test-key", transport=httpx.MockTransport(respond))
    try:
        action = await planner.next_action(
            TaskRequest(task="查询"), {"tools": [], "skills": []}, []
        )
        assert action.answer == "完成"
        assert len(calls) == 1
    finally:
        await planner.close()


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={"choices": [{"message": {"content": "not-json"}}]}),
    ],
)
async def test_openai_planner_returns_stable_errors(response):
    planner = OpenAIPlanner(
        PlannerConfig(), "test-key", transport=httpx.MockTransport(lambda _: response)
    )
    try:
        with pytest.raises(PlanningError) as failed:
            await planner.next_action(TaskRequest(task="查询"), {}, [])
        expected = "MODEL_TRANSPORT_ERROR" if response.status_code >= 500 else "INVALID_ACTION"
        assert failed.value.code == expected
        assert failed.value.retryable is (response.status_code >= 500)
    finally:
        await planner.close()
