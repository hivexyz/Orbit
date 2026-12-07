"""SQLite 任务账本：状态与结束事件原子提交，服务重启不会重放运行中的写操作。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from orbit.config.models import RuntimeConfig
from orbit.domain.models import (
    BudgetUsage,
    CompletedStep,
    Error,
    Evidence,
    TaskRecord,
    TaskReport,
    TaskRequest,
    TaskStatus,
    TaskSummary,
    TraceEvent,
    utc_now,
)
from orbit.domain.reports import bound_report
from orbit.platform.environment import restrict_file
from orbit.platform.locking import ProcessFileLock
from orbit.security.redaction import Redactor


class QueueFull(Exception):
    pass


class IdempotencyConflict(Exception):
    pass


class TraceLimitExceeded(Exception):
    pass


class TaskStore:
    def __init__(self, config: RuntimeConfig, redactor: Redactor) -> None:
        self.config = config
        self.redactor = redactor
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._lease: ProcessFileLock | None = None

    async def open(self) -> None:
        path = Path(self.config.database)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lease = ProcessFileLock(Path(str(path) + ".lock"))
        try:
            # SQLite 后端采用单服务实例；第二个进程启动失败，避免错误恢复其他实例的任务。
            self._lease.acquire()
            self._connection = await aiosqlite.connect(path, isolation_level=None)
            await asyncio.to_thread(restrict_file, path)
            self._connection.row_factory = aiosqlite.Row
            await self._connection.execute("PRAGMA journal_mode=WAL")
            await self._connection.execute("PRAGMA foreign_keys=ON")
            await self._connection.execute("PRAGMA busy_timeout=5000")
            await self._connection.execute("PRAGMA synchronous=FULL")
            cursor = await self._connection.execute("PRAGMA user_version")
            row = await cursor.fetchone()
            assert row is not None
            version = row[0]
            if version not in {0, 1, 2}:
                raise ValueError(f"不支持数据库版本 {version}")
            await self._connection.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL UNIQUE,
                    owner TEXT NOT NULL, request TEXT NOT NULL, idempotency_key TEXT,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    output TEXT, error TEXT, UNIQUE(owner, idempotency_key)
                );
                CREATE INDEX IF NOT EXISTS tasks_pending ON tasks(status, created_at);
                CREATE INDEX IF NOT EXISTS tasks_owner ON tasks(owner, created_at);
                CREATE INDEX IF NOT EXISTS tasks_cleanup ON tasks(status, updated_at);
                CREATE TABLE IF NOT EXISTS events (
                    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL, event TEXT NOT NULL,
                    PRIMARY KEY(task_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS feedback (
                    task_id TEXT PRIMARY KEY REFERENCES tasks(task_id) ON DELETE CASCADE,
                    accepted INTEGER NOT NULL, comment TEXT NOT NULL, ts TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS evidence (
                    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                    evidence_id TEXT NOT NULL, metadata TEXT NOT NULL, output TEXT NOT NULL,
                    PRIMARY KEY(task_id, evidence_id)
                );
            """)
            # 旧账本保留任务和幂等键，只增加可空报告字段，迁移放在同一事务内。
            async with self.transaction() as connection:
                cursor = await connection.execute("PRAGMA table_info(tasks)")
                columns = {item[1] for item in await cursor.fetchall()}
                if "report" not in columns:
                    await connection.execute("ALTER TABLE tasks ADD COLUMN report TEXT")
                await connection.execute("PRAGMA user_version=2")
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
        if self._lease is not None:
            self._lease.release()
            self._lease = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        assert self._connection is not None
        async with self._lock:
            try:
                # BEGIN 的线程操作也可能在取消后完成，必须纳入同一回滚保护范围。
                await self._connection.execute("BEGIN IMMEDIATE")
                yield self._connection
                await self._connection.commit()
            except BaseException:
                await self._connection.rollback()
                raise

    @staticmethod
    def _record(row: aiosqlite.Row) -> TaskRecord:
        return TaskRecord(
            task_id=row["task_id"],
            trace_id=row["trace_id"],
            owner=row["owner"],
            request=TaskRequest.model_validate_json(row["request"]),
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            output=json.loads(row["output"]) if row["output"] is not None else None,
            error=Error.model_validate_json(row["error"]) if row["error"] else None,
            report=TaskReport.model_validate_json(row["report"]) if row["report"] else None,
        )

    async def create(
        self,
        owner: str,
        request: TaskRequest,
        idempotency_key: str | None,
    ) -> tuple[TaskRecord, bool]:
        serialized = json.dumps(
            request.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        async with self.transaction() as connection:
            if idempotency_key is not None:
                cursor = await connection.execute(
                    "SELECT * FROM tasks WHERE owner=? AND idempotency_key=?",
                    (owner, idempotency_key),
                )
                existing = await cursor.fetchone()
                if existing:
                    normalized = json.dumps(
                        TaskRequest.model_validate_json(existing["request"]).model_dump(
                            mode="json"
                        ),
                        sort_keys=True,
                        ensure_ascii=False,
                        allow_nan=False,
                    )
                    if normalized != serialized:
                        raise IdempotencyConflict
                    return self._record(existing), False
            cursor = await connection.execute("SELECT COUNT(*) FROM tasks WHERE status='pending'")
            count = await cursor.fetchone()
            assert count is not None
            if count[0] >= self.config.max_pending_tasks:
                raise QueueFull
            now = utc_now()
            record = TaskRecord(
                task_id=uuid4().hex,
                trace_id=uuid4().hex,
                owner=owner,
                request=request,
                status=TaskStatus.PENDING,
                created_at=now,
                updated_at=now,
            )
            await connection.execute(
                "INSERT INTO tasks (task_id,trace_id,owner,request,idempotency_key,status,"
                "created_at,updated_at,output,error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                (
                    record.task_id,
                    record.trace_id,
                    owner,
                    serialized,
                    idempotency_key,
                    record.status.value,
                    now,
                    now,
                ),
            )
            await self._event(
                connection, record.task_id, "task_queued", {"request": request.model_dump()}
            )
            return record, True

    async def get(self, task_id: str, owner: str | None = None) -> TaskRecord | None:
        assert self._connection is not None
        async with self._lock:
            sql = "SELECT * FROM tasks WHERE task_id=?"
            params: tuple[str, ...] = (task_id,)
            if owner is not None:
                sql += " AND owner=?"
                params += (owner,)
            cursor = await self._connection.execute(sql, params)
            row = await cursor.fetchone()
            return self._record(row) if row else None

    async def claim(self) -> TaskRecord | None:
        async with self.transaction() as connection:
            cursor = await connection.execute(
                "SELECT * FROM tasks WHERE status='pending' ORDER BY created_at, task_id LIMIT 1"
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            record = self._record(row)
            record.status = TaskStatus.RUNNING
            record.updated_at = utc_now()
            await connection.execute(
                "UPDATE tasks SET status='running', updated_at=? WHERE task_id=?",
                (record.updated_at, record.task_id),
            )
            await self._event(connection, record.task_id, "task_start", {})
            return record

    async def finish(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        output: Any = None,
        error: Error | None = None,
        report: TaskReport | None = None,
    ) -> bool:
        if status not in {TaskStatus.SUCCEEDED, TaskStatus.FAILED}:
            raise ValueError("finish 仅接受成功或失败状态")
        async with self.transaction() as connection:
            cursor = await connection.execute(
                "SELECT status FROM tasks WHERE task_id=?", (task_id,)
            )
            row = await cursor.fetchone()
            if not row or row[0] != TaskStatus.RUNNING:
                return False
            clean_output = self.redactor.redact(output)
            clean_error = self.redactor.redact(error.model_dump()) if error else None
            clean_report = self.redactor.redact(report.model_dump(mode="json")) if report else None
            await connection.execute(
                "UPDATE tasks SET status=?, updated_at=?, output=?, error=?, report=? "
                "WHERE task_id=?",
                (
                    status.value,
                    utc_now(),
                    json.dumps(clean_output, ensure_ascii=False, allow_nan=False),
                    json.dumps(clean_error, ensure_ascii=False) if clean_error else None,
                    json.dumps(clean_report, ensure_ascii=False) if clean_report else None,
                    task_id,
                ),
            )
            await self._event(
                connection,
                task_id,
                "task_end",
                {
                    "status": status.value,
                    "output": clean_output,
                    "error": clean_error,
                    "report": clean_report,
                },
            )
            return True

    async def cancel(
        self, task_id: str, owner: str, report: TaskReport | None = None
    ) -> TaskRecord | None:
        async with self.transaction() as connection:
            cursor = await connection.execute(
                "SELECT * FROM tasks WHERE task_id=? AND owner=?", (task_id, owner)
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            if row["status"] in {TaskStatus.PENDING, TaskStatus.RUNNING}:
                await connection.execute(
                    "UPDATE tasks SET status='cancelled', updated_at=?, report=? WHERE task_id=?",
                    (
                        utc_now(),
                        json.dumps(self.redactor.redact(report.model_dump())) if report else None,
                        task_id,
                    ),
                )
                await self._event(connection, task_id, "task_end", {"status": "cancelled"})
            cursor = await connection.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,))
            current = await cursor.fetchone()
            assert current is not None
            return self._record(current)

    async def recover(self) -> int:
        async with self.transaction() as connection:
            cursor = await connection.execute("SELECT task_id FROM tasks WHERE status='running'")
            rows = list(await cursor.fetchall())
            error = Error(
                code="EXECUTION_INTERRUPTED", message="服务中断，执行结果未知，请人工确认后重试"
            )
            for row in rows:
                task_id = row[0]
                cursor = await connection.execute(
                    "SELECT metadata FROM evidence WHERE task_id=?", (task_id,)
                )
                evidence = [
                    Evidence.model_validate_json(item[0]) for item in await cursor.fetchall()
                ]
                usage = BudgetUsage(usage_complete=False)
                cursor = await connection.execute(
                    "SELECT event FROM events WHERE task_id=? ORDER BY sequence DESC", (task_id,)
                )
                max_step = 0
                usage_found = False
                async for item in cursor:
                    event = TraceEvent.model_validate_json(item[0])
                    max_step = max(max_step, event.step)
                    if not usage_found and event.event_type in {"model_call", "model_usage"}:
                        usage = BudgetUsage.model_validate(event.payload).model_copy(
                            update={"usage_complete": False, "remaining_seconds": 0}
                        )
                        usage_found = True
                usage.tool_calls = max(usage.tool_calls, max_step)
                report = TaskReport(
                    completed=False,
                    termination_reason="interrupted",
                    answer="服务中断；已归档的工具结果仍可读取，未确认的外部操作需核对。",
                    completed_steps=[
                        CompletedStep(kind="tool", name=item.tool, evidence_ids=[item.evidence_id])
                        for item in evidence[-self.config.memory.max_completed_entries :]
                    ],
                    completed_steps_total=len(evidence),
                    evidence=evidence[-self.config.memory.max_evidence_entries :],
                    unfinished=[error.message],
                    usage=usage,
                )
                # 恢复只汇总已经持久化的事实，不把运行中的工具假定为成功。
                bound_report(report, self.config.memory.max_report_bytes)
                partial = {
                    "partial": True,
                    "evidence_ids": [item.evidence_id for item in report.evidence],
                }
                await connection.execute(
                    "UPDATE tasks SET status='failed', error=?, updated_at=?, output=?, report=? "
                    "WHERE task_id=?",
                    (
                        error.model_dump_json(),
                        utc_now(),
                        json.dumps(partial),
                        report.model_dump_json(),
                        task_id,
                    ),
                )
                await self._event(
                    connection,
                    task_id,
                    "task_end",
                    {
                        "status": "failed",
                        "error": error.model_dump(),
                        "recovered": True,
                        "report": report.model_dump(),
                    },
                )
            return len(rows)

    async def _event(
        self,
        connection: aiosqlite.Connection,
        task_id: str,
        event_type: str,
        payload: dict[str, Any],
        **fields: Any,
    ) -> None:
        cursor = await connection.execute("SELECT trace_id FROM tasks WHERE task_id=?", (task_id,))
        row = await cursor.fetchone()
        if not row:
            raise KeyError(task_id)
        cursor = await connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) + 1 FROM events WHERE task_id=?", (task_id,)
        )
        count = await cursor.fetchone()
        assert count is not None
        sequence = count[0]
        if sequence > self.config.max_trace_events and event_type != "task_end":
            raise TraceLimitExceeded("任务轨迹事件数超过上限")
        cleaned = self.redactor.redact(payload)
        serialized = json.dumps(cleaned, ensure_ascii=False, allow_nan=False)
        if len(serialized.encode()) > self.config.trace_payload_max_bytes:
            # 截断只影响观测，不改变工具返回给业务执行器的结果。
            cleaned = {
                "truncated": True,
                "preview": serialized[: self.config.trace_payload_max_bytes // 4],
            }
        event = TraceEvent(
            task_id=task_id,
            trace_id=row[0],
            sequence=sequence,
            ts=utc_now(),
            event_type=event_type,
            payload=cleaned,
            **fields,
        )
        await connection.execute(
            "INSERT INTO events VALUES (?, ?, ?)", (task_id, sequence, event.model_dump_json())
        )

    async def append_event(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        step: int = 0,
        call_id: str | None = None,
        skill: str | None = None,
        workflow: str | None = None,
        tool: str | None = None,
    ) -> None:
        async with self.transaction() as connection:
            await self._event(
                connection,
                task_id,
                event_type,
                payload,
                step=step,
                call_id=call_id,
                skill=skill,
                workflow=workflow,
                tool=tool,
            )

    async def events(self, task_id: str, after: int = 0, limit: int = 100) -> list[TraceEvent]:
        assert self._connection is not None
        async with self._lock:
            cursor = await self._connection.execute(
                "SELECT event FROM events WHERE task_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                (task_id, after, limit),
            )
            return [TraceEvent.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def add_feedback(self, task_id: str, owner: str, accepted: bool, comment: str) -> bool:
        async with self.transaction() as connection:
            cursor = await connection.execute(
                "SELECT status FROM tasks WHERE task_id=? AND owner=?", (task_id, owner)
            )
            row = await cursor.fetchone()
            if not row or row[0] not in {"succeeded", "failed", "cancelled"}:
                return False
            await connection.execute(
                "INSERT INTO feedback VALUES (?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
                "accepted=excluded.accepted, comment=excluded.comment, ts=excluded.ts",
                (task_id, int(accepted), self.redactor.text(comment), utc_now()),
            )
            return True

    async def counts(self) -> dict[str, int]:
        assert self._connection is not None
        async with self._lock:
            cursor = await self._connection.execute(
                "SELECT status, COUNT(*) FROM tasks GROUP BY status"
            )
            return {row[0]: row[1] for row in await cursor.fetchall()}

    async def owner_counts(self, owner: str) -> dict[str, int]:
        assert self._connection is not None
        async with self._lock:
            cursor = await self._connection.execute(
                "SELECT status, COUNT(*) FROM tasks WHERE owner=? GROUP BY status", (owner,)
            )
            return {row[0]: row[1] for row in await cursor.fetchall()}

    async def list_tasks(
        self,
        owner: str,
        *,
        limit: int = 50,
        before: str | None = None,
        status: TaskStatus | None = None,
    ) -> list[TaskSummary]:
        assert self._connection is not None
        async with self._lock:
            conditions = ["owner=?"]
            parameters: list[Any] = [owner]
            if before:
                cursor = await self._connection.execute(
                    "SELECT created_at FROM tasks WHERE task_id=? AND owner=?", (before, owner)
                )
                anchor = await cursor.fetchone()
                if anchor is None:
                    raise ValueError("任务列表游标无效或已过期")
                conditions.append("(created_at, task_id) < (?, ?)")
                parameters.extend([anchor[0], before])
            if status:
                conditions.append("status=?")
                parameters.append(status.value)
            parameters.append(limit)
            cursor = await self._connection.execute(
                "SELECT task_id, trace_id, request, status, created_at, updated_at "
                "FROM tasks WHERE "
                + " AND ".join(conditions)
                + " ORDER BY created_at DESC, task_id DESC LIMIT ?",
                parameters,
            )
            # 列表不加载工具结果和轨迹，避免分页返回把大结果整体读入内存。
            return [
                TaskSummary(
                    task_id=row["task_id"],
                    trace_id=row["trace_id"],
                    task=json.loads(row["request"])["task"],
                    status=row["status"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                for row in await cursor.fetchall()
            ]

    async def prune(self, before: str, batch_size: int = 1000) -> int:
        async with self.transaction() as connection:
            cursor = await connection.execute(
                "DELETE FROM tasks WHERE task_id IN (SELECT task_id FROM tasks "
                "WHERE status IN ('succeeded','failed','cancelled') AND updated_at<? "
                "ORDER BY updated_at LIMIT ?)",
                (before, batch_size),
            )
            # 外键级联清理轨迹和反馈，不删除待执行或运行中的任务。
            return cursor.rowcount

    async def put_evidence(self, task_id: str, evidence: Evidence, output: Any) -> None:
        async with self.transaction() as connection:
            await connection.execute(
                "INSERT INTO evidence VALUES (?, ?, ?, ?)",
                (
                    task_id,
                    evidence.evidence_id,
                    json.dumps(self.redactor.redact(evidence.model_dump()), ensure_ascii=False),
                    json.dumps(self.redactor.redact(output), ensure_ascii=False, allow_nan=False),
                ),
            )

    async def get_evidence(self, task_id: str, evidence_id: str) -> tuple[Evidence, Any] | None:
        assert self._connection is not None
        async with self._lock:
            cursor = await self._connection.execute(
                "SELECT metadata, output FROM evidence WHERE task_id=? AND evidence_id=?",
                (task_id, evidence_id),
            )
            row = await cursor.fetchone()
            return (Evidence.model_validate_json(row[0]), json.loads(row[1])) if row else None

    async def list_evidence(self, task_id: str, after: str = "", limit: int = 20) -> list[Evidence]:
        assert self._connection is not None
        async with self._lock:
            cursor = await self._connection.execute(
                "SELECT metadata FROM evidence WHERE task_id=? AND evidence_id>? "
                "ORDER BY evidence_id LIMIT ?",
                (task_id, after, limit),
            )
            return [Evidence.model_validate_json(row[0]) for row in await cursor.fetchall()]
