import asyncio
import json

import httpx

from orbit.agent.engine import Agent
from orbit.config.models import PlannerConfig
from orbit.domain.models import TaskRequest
from orbit.llm.openai import OpenAIPlanner
from orbit.workflows.registry import WorkflowRegistry


async def test_concurrent_model_usage_is_isolated_per_task(make_context):
    async def respond(request):
        content = json.loads(json.loads(request.content)["messages"][1]["content"])
        input_tokens = 100 if content["request"]["task"] == "first" else 200
        await asyncio.sleep(0.01)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"kind":"final","answer":"完成"}'}}],
                "usage": {"prompt_tokens": input_tokens, "completion_tokens": 20},
            },
        )

    planner = OpenAIPlanner(PlannerConfig(), "test-key", transport=httpx.MockTransport(respond))
    agent = Agent(planner, WorkflowRegistry())
    first, second = make_context(), make_context()
    try:
        results = await asyncio.gather(
            agent.execute(TaskRequest(task="first"), first),
            agent.execute(TaskRequest(task="second"), second),
        )
        assert [result.report.usage.input_tokens for result in results] == [100, 200]
        assert all(result.report.usage.output_tokens == 20 for result in results)
        assert all(result.report.usage.estimated_calls == 0 for result in results)
    finally:
        await planner.close()
