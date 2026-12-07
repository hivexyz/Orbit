import asyncio

import pytest

from orbit.application.service import TaskService
from orbit.domain.models import Principal, TaskRequest, TaskStatus
from orbit.tools.base import ToolRegistry
from tests.support.tools import StubTool


def service_with_tool(settings, tool):
    registry = ToolRegistry()
    registry.register(tool)
    return TaskService(settings, registry=registry)


async def wait_for_status(service, task_id, expected):
    async with asyncio.timeout(3):
        while True:
            record = await service.store.get(task_id)
            if record.status == expected:
                return record
            await asyncio.sleep(0.01)


async def test_service_runs_real_metric_workflow(settings):
    service = TaskService(settings)
    await service.start()
    try:
        task, _ = await service.submit(
            Principal(name="local"),
            TaskRequest(
                task="指标简报",
                workflow="metric_brief",
                inputs={"path": "examples/data/metrics.csv"},
            ),
        )
        result = await wait_for_status(service, task.task_id, TaskStatus.SUCCEEDED)
        assert result.output["summary"] == {"count": 3, "total": 162.0, "average": 54.0}
        calls = [
            e.tool for e in await service.store.events(task.task_id) if e.event_type == "tool_call"
        ]
        assert calls == ["metric_query", "metric_summary"]
    finally:
        await service.stop()


async def test_service_cancellation_terminates_running_tool(settings):
    tool = StubTool(delay=30)
    service = service_with_tool(settings, tool)
    await service.start()
    try:
        task, _ = await service.submit(
            Principal(name="local"), TaskRequest(task="查询", tool="sample")
        )
        await tool.started.wait()
        cancelled = await service.cancel(task.task_id, "local")
        assert cancelled.status == TaskStatus.CANCELLED
        async with asyncio.timeout(1):
            await tool.cancelled.wait()
        assert (await service.store.get(task.task_id)).status == TaskStatus.CANCELLED
    finally:
        await service.stop()


async def test_service_enforces_total_task_deadline(settings):
    settings.runtime.task_timeout_seconds = 0.03
    tool = StubTool(delay=30)
    service = service_with_tool(settings, tool)
    await service.start()
    try:
        task, _ = await service.submit(
            Principal(name="local"), TaskRequest(task="查询", tool="sample")
        )
        result = await wait_for_status(service, task.task_id, TaskStatus.FAILED)
        assert result.error.code == "TASK_TIMEOUT"
        assert tool.cancelled.is_set()
    finally:
        await service.stop()


async def test_service_shutdown_keeps_pending_tasks_and_does_not_replay_running(settings):
    settings.runtime.concurrency = 1
    first_tool = StubTool(delay=30)
    first = service_with_tool(settings, first_tool)
    await first.start()
    running, _ = await first.submit(
        Principal(name="local"), TaskRequest(task="第一任务", tool="sample")
    )
    await first_tool.started.wait()
    pending, _ = await first.submit(
        Principal(name="local"), TaskRequest(task="第二任务", tool="sample")
    )
    await first.stop()

    second_tool = StubTool()
    second = service_with_tool(settings, second_tool)
    await second.start()
    try:
        assert (await second.store.get(running.task_id)).error.code == "EXECUTION_INTERRUPTED"
        await wait_for_status(second, pending.task_id, TaskStatus.SUCCEEDED)
        assert len(second_tool.calls) == 1
    finally:
        await second.stop()


async def test_service_concurrency_has_a_hard_limit(settings):
    settings.runtime.concurrency = 2
    released = asyncio.Event()
    two_started = asyncio.Event()
    active = 0
    maximum = 0

    class GatedTool(StubTool):
        async def execute(self, payload):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            if active == 2:
                two_started.set()
            try:
                await released.wait()
                return await super().execute(payload)
            finally:
                active -= 1

    service = service_with_tool(settings, GatedTool())
    await service.start()
    try:
        tasks = [
            await service.submit(
                Principal(name="local"), TaskRequest(task=f"查询{i}", tool="sample")
            )
            for i in range(3)
        ]
        async with asyncio.timeout(2):
            await two_started.wait()
        assert (await service.store.counts()) == {"running": 2, "pending": 1}
        released.set()
        for task, _ in tasks:
            await wait_for_status(service, task.task_id, TaskStatus.SUCCEEDED)
        assert maximum == 2
    finally:
        released.set()
        await service.stop()


async def test_service_rejects_credentials_before_persistence(settings):
    service = TaskService(settings)
    await service.start()
    try:
        with pytest.raises(ValueError, match="凭据"):
            await service.submit(
                Principal(name="local"), TaskRequest(task="查询", inputs={"token": "sensitive"})
            )
        assert await service.store.counts() == {}
    finally:
        await service.stop()
