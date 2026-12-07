import asyncio
from unittest.mock import AsyncMock

import pytest

from orbit.domain.models import Error, TaskRequest, TaskStatus
from orbit.security.redaction import Redactor
from orbit.storage.sqlite import IdempotencyConflict, QueueFull, TaskStore, TraceLimitExceeded


@pytest.fixture
async def store(settings):
    storage = TaskStore(settings.runtime, Redactor(["sensitive-literal"]))
    await storage.open()
    try:
        yield storage
    finally:
        await storage.close()


async def test_store_concurrent_idempotent_submissions_create_one_task(store):
    request = TaskRequest(task="版本")
    records = await asyncio.gather(*(store.create("caller", request, "same") for _ in range(12)))
    assert len({r.task_id for r, _ in records}) == 1
    assert sum(created for _, created in records) == 1
    with pytest.raises(IdempotencyConflict):
        await store.create("caller", TaskRequest(task="其他任务"), "same")
    other, _ = await store.create("other", request, "same")
    assert other.task_id != records[0][0].task_id
    assert await store.get(records[0][0].task_id, "other") is None


async def test_store_completion_and_end_event_commit_together(store):
    record, _ = await store.create("caller", TaskRequest(task="版本"), None)
    assert (await store.claim()).task_id == record.task_id
    assert await store.finish(record.task_id, TaskStatus.SUCCEEDED, output={"value": 3})
    final = await store.get(record.task_id)
    events = await store.events(record.task_id)
    assert final.status == TaskStatus.SUCCEEDED
    assert events[-1].event_type == "task_end"
    assert events[-1].payload["output"] == final.output
    assert [event.sequence for event in events] == [1, 2, 3]
    assert [event.sequence for event in await store.events(record.task_id, after=1, limit=1)] == [2]


async def test_store_cancel_cannot_be_overwritten_by_completion(store):
    record, _ = await store.create("caller", TaskRequest(task="查询"), None)
    await store.claim()
    cancelled = await store.cancel(record.task_id, "caller")
    assert cancelled.status == TaskStatus.CANCELLED
    assert not await store.finish(record.task_id, TaskStatus.SUCCEEDED, output={"ok": True})
    assert (await store.get(record.task_id)).status == TaskStatus.CANCELLED
    assert await store.cancel("missing", "caller") is None


async def test_store_recovery_never_replays_running_work(store):
    running, _ = await store.create("caller", TaskRequest(task="写任务"), None)
    await store.claim()
    pending, _ = await store.create("caller", TaskRequest(task="待读任务"), None)
    assert await store.recover() == 1
    assert (await store.get(running.task_id)).error.code == "EXECUTION_INTERRUPTED"
    assert (await store.get(pending.task_id)).status == TaskStatus.PENDING
    assert (await store.claim()).task_id == pending.task_id


async def test_store_trace_limit_preserves_terminal_transition(store):
    store.config.max_trace_events = 32
    record, _ = await store.create("caller", TaskRequest(task="查询"), None)
    await store.claim()
    for _ in range(30):
        await store.append_event(record.task_id, "observation", {})
    with pytest.raises(TraceLimitExceeded):
        await store.append_event(record.task_id, "observation", {})
    assert await store.finish(
        record.task_id, TaskStatus.FAILED, error=Error(code="TRACE_LIMIT", message="轨迹上限")
    )
    assert (await store.events(record.task_id))[-1].event_type == "task_end"


async def test_store_enforces_queue_capacity_and_redaction(store):
    store.config.max_pending_tasks = 1
    record, _ = await store.create("caller", TaskRequest(task="查询"), None)
    with pytest.raises(QueueFull):
        await store.create("caller", TaskRequest(task="其他"), None)
    await store.claim()
    await store.finish(
        record.task_id,
        TaskStatus.SUCCEEDED,
        output={"token": "secret", "text": "sensitive-literal"},
    )
    assert (await store.get(record.task_id)).output == {"token": "***", "text": "***"}
    assert await store.add_feedback(record.task_id, "caller", True, "sensitive-literal")
    assert not await store.add_feedback(record.task_id, "other", True, "其他调用方")


async def test_store_blocks_second_service_instance(store, settings):
    second = TaskStore(settings.runtime, Redactor())
    with pytest.raises(BlockingIOError):
        await second.open()
    assert second._connection is None
    assert (await store.counts()) == {}


async def test_store_can_reopen_after_owner_releases_lock(store, settings):
    await store.close()
    second = TaskStore(settings.runtime, Redactor())
    await second.open()
    try:
        assert (await second.counts()) == {}
    finally:
        await second.close()


@pytest.mark.parametrize("failure", [OSError("connect failed"), asyncio.CancelledError()])
async def test_store_initialization_failure_releases_database_lock(settings, monkeypatch, failure):
    storage = TaskStore(settings.runtime, Redactor())
    with monkeypatch.context() as patch:
        patch.setattr("orbit.storage.sqlite.aiosqlite.connect", AsyncMock(side_effect=failure))
        with pytest.raises(type(failure)):
            await storage.open()
    assert storage._lease is None and storage._connection is None
    await storage.open()
    await storage.close()
