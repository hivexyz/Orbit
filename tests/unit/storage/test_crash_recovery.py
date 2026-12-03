from orbit.domain.models import BudgetUsage, Evidence, TaskRequest
from orbit.security.redaction import Redactor
from orbit.storage.sqlite import TaskStore


async def test_crash_recovery_keeps_archived_work_and_last_known_usage(settings):
    store = TaskStore(settings.runtime, Redactor())
    await store.open()
    try:
        task, _ = await store.create("local", TaskRequest(task="查询"), None)
        await store.claim()
        evidence = Evidence(
            evidence_id="e_saved",
            tool="query",
            call_id="call",
            step=1,
            output_hash="hash",
            excerpt="value 42",
        )
        await store.put_evidence(task.task_id, evidence, {"value": 42})
        await store.append_event(
            task.task_id,
            "model_call",
            BudgetUsage(
                model_calls=1, input_tokens=100, output_tokens=200, estimated_calls=1
            ).model_dump(),
            step=1,
        )
        await store.append_event(task.task_id, "tool_call", {}, step=2, tool="write")
        assert await store.recover() == 1
        record = await store.get(task.task_id)
        assert record.error.code == "EXECUTION_INTERRUPTED"
        assert record.report.termination_reason == "interrupted"
        assert record.report.completed_steps_total == 1
        assert record.report.usage.tool_calls == 2
        assert record.report.usage.input_tokens == 100
        assert not record.report.usage.usage_complete
        assert (await store.get_evidence(task.task_id, "e_saved"))[1] == {"value": 42}
    finally:
        await store.close()
