import asyncio

from orbit.application.service import TaskService
from orbit.config.models import ToolConfig
from orbit.domain.models import Principal, TaskRequest, TaskStatus
from orbit.tools.base import ToolRegistry
from orbit.workflows.base import Workflow
from orbit.workflows.registry import WorkflowRegistry
from tests.support.tools import StubTool


class TwoStepSkill(Workflow):
    name = "two_step"
    description = "先查询，再等待结果"
    required_tools = ("first", "wait")
    input_schema = {"type": "object", "additionalProperties": False}

    async def run(self, context, arguments):
        result = await context.call_tool("first", {})
        if not result.ok:
            return result
        return await context.call_tool("wait", {})


async def test_timeout_report_retains_successful_steps_and_archived_output(settings):
    settings.runtime.task_timeout_seconds = 0.05
    tools = ToolRegistry()
    tools.register(StubTool(ToolConfig(name="first", kind="builtin", description="查询")))
    tools.register(StubTool(ToolConfig(name="wait", kind="builtin", description="等待"), delay=30))
    skills = WorkflowRegistry()
    skills.register(TwoStepSkill())
    service = TaskService(settings, registry=tools, workflows=skills)
    await service.start()
    try:
        task, _ = await service.submit(
            Principal(name="local"), TaskRequest(task="查询", skill="two_step")
        )
        async with asyncio.timeout(2):
            while True:
                record = await service.store.get(task.task_id)
                if record.status == TaskStatus.FAILED:
                    break
                await asyncio.sleep(0.01)
        assert record.error.code == "TASK_TIMEOUT"
        assert record.report.termination_reason == "timeout"
        assert record.report.completed_steps_total == 1
        assert record.report.usage.tool_calls == 2
        assert record.output["partial"]
        stored = await service.store.get_evidence(
            task.task_id, record.report.evidence[0].evidence_id
        )
        assert stored[1] == {"value": 42}
    finally:
        await service.stop()
