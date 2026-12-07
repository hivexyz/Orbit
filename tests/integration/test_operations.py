from orbit.agent.engine import Agent
from orbit.config.models import PlannerConfig
from orbit.domain.models import TaskRequest, TaskStatus, ToolResult
from orbit.llm.rules import RulePlanner
from orbit.security.redaction import Redactor
from orbit.storage.sqlite import TaskStore
from orbit.workflows.base import Workflow
from orbit.workflows.registry import WorkflowRegistry


async def test_task_list_uses_owner_scoped_cursor(settings):
    store = TaskStore(settings.runtime, Redactor())
    await store.open()
    try:
        first, _ = await store.create("alice", TaskRequest(task="第一条"), None)
        second, _ = await store.create("alice", TaskRequest(task="第二条"), None)
        await store.create("bob", TaskRequest(task="其他调用方"), None)
        page = await store.list_tasks("alice", limit=1)
        assert [task.task_id for task in page] == [second.task_id]
        page = await store.list_tasks("alice", before=second.task_id)
        assert [task.task_id for task in page] == [first.task_id]
    finally:
        await store.close()


async def test_retention_prunes_only_terminal_tasks(settings):
    store = TaskStore(settings.runtime, Redactor())
    await store.open()
    try:
        finished, _ = await store.create("alice", TaskRequest(task="结束任务"), "retained-key")
        await store.claim()
        await store.finish(finished.task_id, TaskStatus.SUCCEEDED, output={"value": 1})
        pending, _ = await store.create("alice", TaskRequest(task="待执行任务"), None)
        assert await store.prune("9999-01-01T00:00:00+00:00") == 1
        assert await store.get(finished.task_id) is None
        assert await store.events(finished.task_id) == []
        assert (await store.get(pending.task_id)).status == TaskStatus.PENDING
    finally:
        await store.close()


async def test_agent_rejects_invalid_skill_output(make_context):
    class InvalidOutputSkill(Workflow):
        name = "invalid_output"
        description = "测试输出契约"
        required_tools = ()
        input_schema = {"type": "object"}
        output_schema = {"type": "object", "required": ["expected"]}

        async def run(self, context, arguments):
            return ToolResult(ok=True, output={"unexpected": "value"})

    skills = WorkflowRegistry()
    skills.register(InvalidOutputSkill())
    result = await Agent(RulePlanner(PlannerConfig()), skills).run_workflow(
        make_context(), "invalid_output", {}
    )
    assert result.error.code == "SKILL_OUTPUT_INVALID"
