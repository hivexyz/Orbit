"""团队存储事务钩子：终态与学习事件必须同事务提交。"""

import pytest

from orbit.domain.team import TeamJob
from orbit.security.redaction import Redactor
from orbit.storage.sqlite import TaskStore
from orbit.storage.team import TeamStore


async def test_terminal_hook_failure_rolls_back_job_terminal_state(settings):
    ledger = TaskStore(settings.runtime, Redactor())
    await ledger.open()
    store = TeamStore(ledger)
    await store.initialize()
    try:
        job, _ = await store.create_job(
            TeamJob(
                owner="alice",
                agent_id="dev",
                agent_revision=1,
                request_id="terminal-hook",
                text="实现",
            )
        )
        events_before = await store.events("alice")

        async def failing_hook(db, job):
            raise RuntimeError("模拟学习事件写入失败")

        store.terminal_hook = failing_hook
        with pytest.raises(RuntimeError):
            await store.save_job(job.model_copy(update={"status": "completed", "output": "完成"}))
        current = await store.job("alice", job.id)
        assert current.status == "queued"
        assert current.revision == 1
        assert await store.events("alice") == events_before
    finally:
        await ledger.close()
