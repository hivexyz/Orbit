import json
import sqlite3

from orbit.domain.models import TaskRequest, TaskStatus
from orbit.security.redaction import Redactor
from orbit.storage.sqlite import TaskStore


async def test_v1_database_migration_preserves_tasks_and_idempotency(settings):
    request = TaskRequest(task="旧任务")
    serialized = json.dumps(request.model_dump(), sort_keys=True, ensure_ascii=False)
    with sqlite3.connect(settings.runtime.database) as connection:
        connection.execute(
            "CREATE TABLE tasks (task_id TEXT PRIMARY KEY,trace_id TEXT NOT NULL UNIQUE,"
            "owner TEXT NOT NULL,request TEXT NOT NULL,idempotency_key TEXT,status TEXT NOT NULL,"
            "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,output TEXT,error TEXT,"
            "UNIQUE(owner,idempotency_key))"
        )
        connection.execute(
            "INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                "old-task",
                "old-trace",
                "local",
                serialized,
                "old-key",
                "succeeded",
                "2026-12-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00",
                '{"value":42}',
                None,
            ),
        )
        connection.execute("PRAGMA user_version=1")
    store = TaskStore(settings.runtime, Redactor())
    await store.open()
    try:
        old = await store.get("old-task", "local")
        assert old.status == TaskStatus.SUCCEEDED
        assert old.output == {"value": 42}
        assert old.report is None
        replay, created = await store.create("local", request, "old-key")
        assert not created
        assert replay.task_id == "old-task"
        with sqlite3.connect(settings.runtime.database) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        await store.close()


def test_redaction_preserves_numeric_usage_but_masks_token_strings():
    redactor = Redactor()
    cleaned = redactor.redact(
        {
            "input_tokens": 123,
            "output_tokens": 42,
            "remaining_tokens": 100,
            "token": "sensitive",
            "nested": {"input_tokens": "sensitive"},
        }
    )
    assert cleaned["input_tokens"] == 123
    assert cleaned["remaining_tokens"] == 100
    assert cleaned["token"] == "***"
    assert cleaned["nested"]["input_tokens"] == "***"
