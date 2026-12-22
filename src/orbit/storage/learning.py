"""V2 持久化：接入、trace、学习候选、发布、绑定与分发共用现有 SQLite 账本。

终态回执、完整度检查、outbox 事件和状态更新在同一事务提交，避免崩溃窗口。
"""

import json
from datetime import datetime
from typing import Any

import aiosqlite

from orbit.domain.learning import (
    TRACE_SCHEMA_VERSION,
    AgentInstallation,
    DeliveryJob,
    ExternalRun,
    LearningJob,
    OutboxEvent,
    RunReceipt,
    RunTraceEvent,
    SkillBinding,
    SkillCandidate,
    SkillRelease,
    SkillState,
    TaskFeedback,
)
from orbit.domain.models import utc_now
from orbit.domain.team import TeamError
from orbit.storage.sqlite import TaskStore


class LearningStore:
    def __init__(self, ledger: TaskStore) -> None:
        self.ledger = ledger

    async def initialize(self) -> None:
        statements = [
            "CREATE TABLE IF NOT EXISTS team_events ("
            "cursor INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL, "
            "subject_id TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS team_events_owner ON team_events(owner,cursor)",
            "CREATE TABLE IF NOT EXISTS agent_installations ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,id))",
            "CREATE TABLE IF NOT EXISTS installation_tokens ("
            "token_hash TEXT PRIMARY KEY, owner TEXT NOT NULL, installation_id TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS installation_tokens_owner "
            "ON installation_tokens(owner,installation_id)",
            "CREATE TABLE IF NOT EXISTS installation_probes ("
            "installation_id TEXT PRIMARY KEY, owner TEXT NOT NULL, nonce TEXT NOT NULL, "
            "expires_at TEXT NOT NULL)",
            "CREATE TABLE IF NOT EXISTS external_runs ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, installation_id TEXT NOT NULL, "
            "agent_id TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,id))",
            "CREATE INDEX IF NOT EXISTS external_runs_installation "
            "ON external_runs(owner,installation_id)",
            "CREATE TABLE IF NOT EXISTS run_trace_events ("
            "owner TEXT NOT NULL, run_id TEXT NOT NULL, event_id TEXT NOT NULL, "
            "sequence INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,run_id,event_id), UNIQUE(owner,run_id,sequence))",
            "CREATE INDEX IF NOT EXISTS run_trace_events_run "
            "ON run_trace_events(owner,run_id,sequence)",
            "CREATE TABLE IF NOT EXISTS task_feedback ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, run_id TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,id))",
            "CREATE INDEX IF NOT EXISTS task_feedback_run ON task_feedback(owner,run_id)",
            "CREATE TABLE IF NOT EXISTS learning_outbox ("
            "cursor INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, run_id TEXT NOT NULL, "
            "kind TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
            "created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS learning_outbox_status ON learning_outbox(status,cursor)",
            "CREATE TABLE IF NOT EXISTS learning_signals ("
            "cursor INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, "
            "source_key TEXT NOT NULL, "
            "skill_id TEXT NOT NULL, release_id TEXT NOT NULL, run_id TEXT NOT NULL, "
            "kind TEXT NOT NULL, signature TEXT NOT NULL, payload TEXT NOT NULL, "
            "job_id TEXT, created_at TEXT NOT NULL, UNIQUE(owner,source_key))",
            "CREATE INDEX IF NOT EXISTS learning_signals_lookup "
            "ON learning_signals(owner,skill_id,release_id,signature,job_id)",
            "CREATE TABLE IF NOT EXISTS learning_jobs ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, fingerprint TEXT NOT NULL, "
            "status TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(owner,id), "
            "UNIQUE(owner,fingerprint))",
            "CREATE TABLE IF NOT EXISTS skill_candidates ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, skill_id TEXT NOT NULL, "
            "base_release_id TEXT NOT NULL, status TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,id))",
            "CREATE INDEX IF NOT EXISTS skill_candidates_skill "
            "ON skill_candidates(owner,skill_id,status)",
            "CREATE TABLE IF NOT EXISTS skill_states ("
            "owner TEXT NOT NULL, skill_id TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,skill_id))",
            "CREATE TABLE IF NOT EXISTS skill_releases ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, skill_id TEXT NOT NULL, "
            "version INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(owner,id), "
            "UNIQUE(owner,skill_id,version))",
            "CREATE INDEX IF NOT EXISTS skill_releases_skill "
            "ON skill_releases(owner,skill_id,version)",
            "CREATE TABLE IF NOT EXISTS skill_bindings ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, installation_id TEXT NOT NULL, "
            "skill_id TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(owner,id), "
            "UNIQUE(owner,installation_id,skill_id))",
            "CREATE INDEX IF NOT EXISTS skill_bindings_installation "
            "ON skill_bindings(owner,installation_id)",
            "CREATE TABLE IF NOT EXISTS delivery_jobs ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, binding_id TEXT NOT NULL, "
            "installation_id TEXT NOT NULL, release_id TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,id))",
            "CREATE INDEX IF NOT EXISTS delivery_jobs_installation "
            "ON delivery_jobs(owner,installation_id)",
        ]
        async with self.ledger.transaction() as db:
            for statement in statements:
                await db.execute(statement)

    @staticmethod
    async def _team_event(
        db: aiosqlite.Connection,
        owner: str,
        kind: str,
        subject_id: str,
        data: dict[str, Any],
    ) -> None:
        await db.execute(
            "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
            (owner, kind, subject_id, json.dumps(data, ensure_ascii=False), utc_now()),
        )

    async def emit_event(
        self, owner: str, kind: str, subject_id: str, data: dict[str, Any]
    ) -> None:
        async with self.ledger.transaction() as db:
            await self._team_event(db, owner, kind, subject_id, data)

    # ---------------------------------------------------------------- 接入实例

    async def create_installation(
        self, installation: AgentInstallation, token_hash: str, token_prefix: str
    ) -> AgentInstallation:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT 1 FROM agent_installations WHERE owner=? AND id=?",
                (installation.owner, installation.id),
            )
            if await cursor.fetchone():
                raise TeamError("INSTALLATION_EXISTS", "接入实例已存在", 409)
            stored = installation.model_copy(update={"token_prefix": token_prefix, "revision": 1})
            await db.execute(
                "INSERT INTO agent_installations VALUES (?,?,?)",
                (stored.owner, stored.id, stored.model_dump_json()),
            )
            await db.execute(
                "INSERT INTO installation_tokens VALUES (?,?,?)",
                (token_hash, stored.owner, stored.id),
            )
            await self._team_event(
                db,
                stored.owner,
                "installation_created",
                stored.id,
                {"engine": stored.engine, "agent_id": stored.agent_id},
            )
            return stored

    async def update_installation(
        self,
        installation: AgentInstallation,
        *,
        expected_revision: int,
        emit: bool = True,
        event_kind: str = "installation_changed",
    ) -> AgentInstallation:
        async with self.ledger.transaction() as db:
            current = await self._load_installation(db, installation.owner, installation.id)
            if current.revision != expected_revision:
                raise TeamError("STALE_CONFIG", "接入实例状态已变化，请刷新后重试", 409)
            updated = installation.model_copy(
                update={
                    "revision": current.revision + 1,
                    "created_at": current.created_at,
                    "updated_at": utc_now(),
                }
            )
            await db.execute(
                "UPDATE agent_installations SET payload=? WHERE owner=? AND id=?",
                (updated.model_dump_json(), updated.owner, updated.id),
            )
            if emit:
                await self._team_event(
                    db,
                    updated.owner,
                    event_kind,
                    updated.id,
                    {
                        "connection_state": updated.connection_state,
                        "revision": updated.revision,
                    },
                )
            return updated

    async def _load_installation(
        self, db: aiosqlite.Connection, owner: str, installation_id: str
    ) -> AgentInstallation:
        cursor = await db.execute(
            "SELECT payload FROM agent_installations WHERE owner=? AND id=?",
            (owner, installation_id),
        )
        row = await cursor.fetchone()
        if row is None:
            raise TeamError("INSTALLATION_NOT_FOUND", "接入实例不存在或当前用户无权访问", 404)
        return AgentInstallation.model_validate_json(row[0])

    async def installation(self, owner: str, installation_id: str) -> AgentInstallation:
        async with self.ledger.transaction() as db:
            return await self._load_installation(db, owner, installation_id)

    async def installations(self, owner: str) -> list[AgentInstallation]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM agent_installations WHERE owner=? ORDER BY rowid",
                (owner,),
            )
            return [
                AgentInstallation.model_validate_json(row[0]) for row in await cursor.fetchall()
            ]

    async def delete_installation(self, owner: str, installation_id: str) -> AgentInstallation:
        """删除接入实例及凭据、安装关系；保留历史 trace。"""
        async with self.ledger.transaction() as db:
            installation = await self._load_installation(db, owner, installation_id)
            cursor = await db.execute(
                "SELECT COUNT(*) FROM team_jobs WHERE owner=? "
                "AND json_extract(payload,'$.executor')='external' "
                "AND json_extract(payload,'$.installation_id')=? "
                "AND json_extract(payload,'$.status') NOT IN ('completed','failed','cancelled')",
                (owner, installation_id),
            )
            active = await cursor.fetchone()
            if active is not None and active[0]:
                raise TeamError(
                    "INSTALLATION_BUSY", "该接入实例仍有进行中的任务，请先取消或等待完成", 409
                )
            for table in (
                "installation_tokens",
                "installation_probes",
                "skill_bindings",
                "delivery_jobs",
            ):
                await db.execute(
                    f"DELETE FROM {table} WHERE owner=? AND installation_id=?",
                    (owner, installation_id),
                )
            await db.execute(
                "DELETE FROM agent_installations WHERE owner=? AND id=?",
                (owner, installation_id),
            )
            await self._team_event(
                db,
                owner,
                "installation_deleted",
                installation_id,
                {
                    "name": installation.name,
                    "engine": installation.engine,
                    "agent_id": installation.agent_id,
                },
            )
            return installation

    async def installation_by_token(self, token_hash: str) -> AgentInstallation | None:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT owner,installation_id FROM installation_tokens WHERE token_hash=?",
                (token_hash,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            return await self._load_installation(db, row[0], row[1])

    async def save_probe(
        self, owner: str, installation_id: str, nonce: str, expires_at: str
    ) -> None:
        async with self.ledger.transaction() as db:
            await self._load_installation(db, owner, installation_id)
            await db.execute(
                "INSERT INTO installation_probes VALUES (?,?,?,?) "
                "ON CONFLICT(installation_id) DO UPDATE SET owner=excluded.owner, "
                "nonce=excluded.nonce, expires_at=excluded.expires_at",
                (installation_id, owner, nonce, expires_at),
            )

    async def consume_probe(self, installation_id: str, nonce: str, now: str) -> bool:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "DELETE FROM installation_probes WHERE installation_id=? AND nonce=? "
                "AND expires_at>?",
                (installation_id, nonce, now),
            )
            return cursor.rowcount == 1

    # ---------------------------------------------------------------- 运行与 trace

    async def create_run(self, run: ExternalRun) -> tuple[ExternalRun, bool]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM external_runs WHERE owner=? AND id=?", (run.owner, run.id)
            )
            row = await cursor.fetchone()
            if row is not None:
                existing = ExternalRun.model_validate_json(row[0])
                if (
                    existing.installation_id,
                    existing.agent_id,
                    existing.origin,
                    existing.engine_session_id,
                    existing.goal,
                    existing.resumed_from_run_id,
                ) == (
                    run.installation_id,
                    run.agent_id,
                    run.origin,
                    run.engine_session_id,
                    run.goal,
                    run.resumed_from_run_id,
                ):
                    return existing, False
                raise TeamError("RUN_CONFLICT", "相同运行 ID 对应不同内容", 409)
            await db.execute(
                "INSERT INTO external_runs VALUES (?,?,?,?,?,?)",
                (
                    run.owner,
                    run.id,
                    run.installation_id,
                    run.agent_id,
                    run.status,
                    run.model_dump_json(),
                ),
            )
            await self._team_event(
                db,
                run.owner,
                "run_created",
                run.id,
                {"installation_id": run.installation_id, "origin": run.origin},
            )
            return run, True

    async def _load_run(self, db: aiosqlite.Connection, owner: str, run_id: str) -> ExternalRun:
        cursor = await db.execute(
            "SELECT payload FROM external_runs WHERE owner=? AND id=?", (owner, run_id)
        )
        row = await cursor.fetchone()
        if row is None:
            raise TeamError("RUN_NOT_FOUND", "运行不存在或当前用户无权访问", 404)
        return ExternalRun.model_validate_json(row[0])

    async def run(self, owner: str, run_id: str) -> ExternalRun:
        async with self.ledger.transaction() as db:
            return await self._load_run(db, owner, run_id)

    async def runs(
        self, owner: str, installation_id: str | None = None, limit: int = 200
    ) -> list[ExternalRun]:
        async with self.ledger.transaction() as db:
            if installation_id is None:
                cursor = await db.execute(
                    "SELECT payload FROM external_runs WHERE owner=? ORDER BY rowid DESC LIMIT ?",
                    (owner, limit),
                )
            else:
                cursor = await db.execute(
                    "SELECT payload FROM external_runs WHERE owner=? AND installation_id=? "
                    "ORDER BY rowid DESC LIMIT ?",
                    (owner, installation_id, limit),
                )
            return [ExternalRun.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def _write_run(self, db: aiosqlite.Connection, run: ExternalRun) -> ExternalRun:
        updated = run.model_copy(update={"revision": run.revision + 1, "updated_at": utc_now()})
        await db.execute(
            "UPDATE external_runs SET status=?, payload=? WHERE owner=? AND id=?",
            (updated.status, updated.model_dump_json(), updated.owner, updated.id),
        )
        return updated

    @staticmethod
    def _event_for_storage(event: RunTraceEvent) -> RunTraceEvent:
        return RunTraceEvent.model_validate(event.model_dump(exclude={"received_at"}), strict=False)

    @staticmethod
    def _same_event(left: RunTraceEvent, right: RunTraceEvent) -> bool:
        return left.model_dump(exclude={"received_at"}) == right.model_dump(exclude={"received_at"})

    async def _events_tx(
        self, db: aiosqlite.Connection, owner: str, run_id: str
    ) -> list[RunTraceEvent]:
        cursor = await db.execute(
            "SELECT payload FROM run_trace_events WHERE owner=? AND run_id=? ORDER BY sequence",
            (owner, run_id),
        )
        return [RunTraceEvent.model_validate_json(row[0]) for row in await cursor.fetchall()]

    def _clean_event(self, event: RunTraceEvent) -> RunTraceEvent:
        cleaned_payload = self.ledger.redactor.redact(event.payload)
        cleaned_refs = self.ledger.redactor.redact(event.artifact_refs)
        serialized = json.dumps(cleaned_payload, ensure_ascii=False, allow_nan=False)
        if len(serialized.encode()) > self.ledger.config.trace_payload_max_bytes:
            cleaned_payload = {
                "truncated": True,
                "preview": serialized[: self.ledger.config.trace_payload_max_bytes // 4],
            }
        return event.model_copy(update={"payload": cleaned_payload, "artifact_refs": cleaned_refs})

    async def _record_used_skill(
        self,
        db: aiosqlite.Connection,
        run: ExternalRun,
        entry: dict[str, Any],
        *,
        evidence: str,
    ) -> None:
        """只按组件观察到的加载/使用记录版本，并同步绑定最后实际使用版本。"""
        if not isinstance(entry, dict):
            return
        skill_id = entry.get("skill_id")
        release_id = entry.get("release_id")
        name = entry.get("name")
        loaded = entry.get("loaded", True)
        verified = False
        release: SkillRelease | None = None
        if isinstance(release_id, str) and release_id:
            cursor = await db.execute(
                "SELECT payload FROM skill_releases WHERE owner=? AND id=?",
                (run.owner, release_id),
            )
            row = await cursor.fetchone()
            if row is not None:
                release = SkillRelease.model_validate_json(row[0])
                if not skill_id:
                    skill_id = release.skill_id
                if not isinstance(skill_id, str) or skill_id == release.skill_id:
                    verified = True
                    name = name or release.name
        record = {
            "skill_id": skill_id,
            "name": name,
            "release_id": release_id,
            "version": release.version if release else entry.get("version"),
            "package_hash": release.package_hash if release else entry.get("package_hash"),
            "content_hash": release.content_hash if release else entry.get("content_hash"),
            "loaded": loaded,
            "evidence": evidence,
            "verified": verified,
            "observed_at": entry.get("observed_at") or utc_now(),
        }
        key = (
            record["skill_id"],
            record["name"],
            record["release_id"],
            record["version"],
        )
        existing_index = next(
            (
                index
                for index, item in enumerate(run.used_skills)
                if (
                    item.get("skill_id"),
                    item.get("name"),
                    item.get("release_id"),
                    item.get("version"),
                )
                == key
            ),
            None,
        )
        if existing_index is None:
            run.used_skills.append(record)
        else:
            current = run.used_skills[existing_index]
            # trace 事件比回执更强；未知不能覆盖已观察到的实际加载。
            if current.get("loaded") is not True or loaded is True:
                run.used_skills[existing_index] = {**current, **record}
        if loaded is True and verified and release is not None and isinstance(skill_id, str):
            cursor = await db.execute(
                "SELECT payload FROM skill_bindings WHERE owner=? AND installation_id=? "
                "AND skill_id=?",
                (run.owner, run.installation_id, skill_id),
            )
            row = await cursor.fetchone()
            if row is not None:
                binding = SkillBinding.model_validate_json(row[0])
                if binding.sync_status not in {"revoked", "cleaned"}:
                    updated = binding.model_copy(
                        update={
                            "last_used_release_id": release.id,
                            "last_used_version": release.version,
                            "last_used_run_id": run.id,
                            "last_used_at": utc_now(),
                            "revision": binding.revision + 1,
                            "updated_at": utc_now(),
                        }
                    )
                    await db.execute(
                        "UPDATE skill_bindings SET payload=? WHERE owner=? AND id=?",
                        (updated.model_dump_json(), updated.owner, updated.id),
                    )
                    await self._team_event(
                        db,
                        run.owner,
                        "skill_used",
                        updated.id,
                        {"run_id": run.id, "release_id": release.id},
                    )

    async def _refresh_run_from_events(self, db: aiosqlite.Connection, run: ExternalRun) -> None:
        events = await self._events_tx(db, run.owner, run.id)
        sequences = sorted({event.sequence for event in events})
        present = set(sequences)
        run.max_sequence = sequences[-1] if sequences else 0
        contiguous = 0
        while contiguous + 1 in present:
            contiguous += 1
        run.last_contiguous_sequence = contiguous
        limit = max(run.receipt.last_sequence if run.receipt else 0, run.max_sequence)
        run.missing_sequences = [index for index in range(1, limit + 1) if index not in present]
        # 未闭合的工具调用保持结果未知，不能由重试推断成功或重新执行。
        started: dict[str, dict[str, Any]] = {}
        for event in events:
            if event.kind == "tool_started":
                call_id = event.call_id or str(event.payload.get("call_id") or event.sequence)
                started[call_id] = {
                    "call_id": call_id,
                    "tool_name": event.payload.get("tool_name")
                    or event.payload.get("name")
                    or "unknown",
                    "permission": event.payload.get("permission", "unknown"),
                    "sequence": event.sequence,
                    "outcome": "unknown",
                }
            elif event.kind in {"tool_finished", "tool_failed"}:
                call_id = event.call_id or str(event.payload.get("call_id") or "")
                if call_id:
                    started.pop(call_id, None)
        run.unknown_tool_calls = sorted(started.values(), key=lambda item: item["sequence"])
        for event in events:
            if event.kind != "skill_loaded":
                continue
            payload = dict(event.payload)
            payload.setdefault("observed_at", event.occurred_at)
            await self._record_used_skill(db, run, payload, evidence="trace_event")

    async def append_trace_events(
        self, owner: str, run_id: str, events: list[RunTraceEvent]
    ) -> dict[str, Any]:
        """批量接收事件；按 event_id 与运行序号去重，保留缺口并原子推进终态。"""
        accepted: list[str] = []
        duplicates: list[str] = []
        rejected: list[dict[str, str]] = []
        finalized = False
        async with self.ledger.transaction() as db:
            run = await self._load_run(db, owner, run_id)
            for event in events:
                if event.schema_version != TRACE_SCHEMA_VERSION:
                    rejected.append({"event_id": event.event_id, "code": "UNSUPPORTED_SCHEMA"})
                    continue
                if event.run_id != run_id:
                    rejected.append({"event_id": event.event_id, "code": "RUN_MISMATCH"})
                    continue
                cursor = await db.execute(
                    "SELECT payload FROM run_trace_events WHERE owner=? AND run_id=? "
                    "AND event_id=?",
                    (owner, run_id, event.event_id),
                )
                row = await cursor.fetchone()
                if row is not None:
                    existing = RunTraceEvent.model_validate_json(row[0])
                    if self._same_event(existing, event):
                        duplicates.append(event.event_id)
                    else:
                        rejected.append({"event_id": event.event_id, "code": "EVENT_ID_CONFLICT"})
                    continue
                if run.receipt is not None and event.sequence > run.receipt.last_sequence:
                    rejected.append({"event_id": event.event_id, "code": "SEQUENCE_AFTER_TERMINAL"})
                    continue
                if run.finalized:
                    rejected.append({"event_id": event.event_id, "code": "RUN_FINALIZED"})
                    continue
                cursor = await db.execute(
                    "SELECT event_id FROM run_trace_events WHERE owner=? AND run_id=? "
                    "AND sequence=?",
                    (owner, run_id, event.sequence),
                )
                row = await cursor.fetchone()
                if row is not None:
                    rejected.append(
                        {
                            "event_id": event.event_id,
                            "code": "SEQUENCE_CONFLICT",
                            "existing_event_id": str(row[0]),
                        }
                    )
                    continue
                cleaned = self._clean_event(event)
                stored = self._event_for_storage(cleaned)
                await db.execute(
                    "INSERT INTO run_trace_events VALUES (?,?,?,?,?,?)",
                    (
                        owner,
                        run_id,
                        stored.event_id,
                        stored.sequence,
                        stored.kind,
                        stored.model_dump_json(),
                    ),
                )
                accepted.append(stored.event_id)
            if accepted:
                await self._refresh_run_from_events(db, run)
                for event in await self._events_tx(db, owner, run_id):
                    if event.event_id not in set(accepted):
                        continue
                    if not run.sealed:
                        if event.kind in {"waiting", "run_waiting"}:
                            run.status = "waiting"
                            waiting = event.payload.get("waiting_for")
                            run.waiting_for = str(waiting) if waiting else "unknown"
                        elif event.kind == "turn_stopped":
                            waiting = event.payload.get("waiting_for")
                            if waiting:
                                run.status = "waiting"
                                run.waiting_for = str(waiting)
                            elif run.status == "waiting":
                                run.status = "active"
                                run.waiting_for = None
                        elif event.kind == "waiting_resolved":
                            run.status = "active"
                            run.waiting_for = None
                        elif event.kind in {"tool_started", "turn_started", "run_resumed"}:
                            if run.status == "waiting":
                                run.status = "active"
                                run.waiting_for = None
                    if event.kind in {"artifact", "validation"}:
                        if event.artifact_refs:
                            run.artifact_refs = [
                                *run.artifact_refs,
                                *[
                                    ref
                                    for ref in event.artifact_refs
                                    if ref not in run.artifact_refs
                                ],
                            ][-128:]
                if run.receipt is not None and not run.finalized:
                    if not run.missing_sequences and run.max_sequence >= run.receipt.last_sequence:
                        run.completeness = "complete"
                        run.finalized = True
                        run.finalized_at = utc_now()
                        finalized = True
                        await self._insert_outbox_tx(
                            db,
                            run.owner,
                            run.id,
                            "run_terminal",
                            {"complete": True, "status": run.receipt.status},
                        )
                        await self._team_event(
                            db,
                            run.owner,
                            "run_finalized",
                            run.id,
                            {"complete": True, "status": run.receipt.status},
                        )
                    else:
                        run.completeness = "incomplete"
                elif run.receipt is None:
                    run.completeness = "collecting"
                run = await self._write_run(db, run)
            return {
                "accepted_event_ids": accepted,
                "duplicate_event_ids": duplicates,
                "rejected": rejected,
                "missing_sequences": run.missing_sequences,
                "last_contiguous_sequence": run.last_contiguous_sequence,
                "completeness": run.completeness,
                "status": run.status,
                "receipt_received": run.receipt is not None,
                "finalized": finalized,
                "run": run,
            }

    async def record_receipt(
        self, owner: str, run_id: str, receipt: RunReceipt
    ) -> tuple[ExternalRun, bool]:
        finalized = False
        async with self.ledger.transaction() as db:
            run = await self._load_run(db, owner, run_id)
            if run.receipt is not None:
                if run.receipt == receipt:
                    return run, False
                raise TeamError("RECEIPT_CONFLICT", "该运行已有不同的终态回执", 409)
            if run.finalized:
                raise TeamError("RUN_FINALIZED", "运行已经封存", 409)
            if receipt.last_sequence < run.max_sequence:
                raise TeamError(
                    "INVALID_RECEIPT",
                    "终态回执的最后序号小于已接收的事件序号，请核对组件序号",
                    422,
                )
            run.receipt = receipt
            run.status = receipt.status
            run.waiting_for = None
            run.sealed = True
            run.sealed_at = utc_now()
            for ref in receipt.artifact_refs:
                if ref not in run.artifact_refs:
                    run.artifact_refs.append(ref)
            run.artifact_refs = run.artifact_refs[-128:]
            for entry in receipt.used_skills:
                await self._record_used_skill(db, run, entry, evidence="receipt")
            await self._refresh_run_from_events(db, run)
            if run.missing_sequences:
                run.completeness = "incomplete"
            else:
                run.completeness = "complete"
                run.finalized = True
                run.finalized_at = utc_now()
                finalized = True
                await self._insert_outbox_tx(
                    db,
                    owner,
                    run_id,
                    "run_terminal",
                    {"complete": True, "status": receipt.status},
                )
                await self._team_event(
                    db, owner, "run_finalized", run_id, {"complete": True, "status": receipt.status}
                )
            run = await self._write_run(db, run)
            return run, finalized

    async def settle_incomplete_runs(self, cutoff: datetime) -> int:
        settled = 0
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM external_runs WHERE "
                "json_extract(payload,'$.receipt') IS NOT NULL AND "
                "json_extract(payload,'$.finalized')=0"
            )
            for row in await cursor.fetchall():
                run = ExternalRun.model_validate_json(row[0])
                if run.completeness != "incomplete" or not run.sealed_at:
                    continue
                if datetime.fromisoformat(run.sealed_at) > cutoff:
                    continue
                run.completeness = "settled_incomplete"
                run.finalized = True
                run.finalized_at = utc_now()
                run = await self._write_run(db, run)
                await self._insert_outbox_tx(
                    db,
                    run.owner,
                    run.id,
                    "run_terminal",
                    {
                        "complete": False,
                        "reason": "gap_timeout",
                        "missing_sequences": run.missing_sequences,
                        "status": run.receipt.status if run.receipt else None,
                    },
                )
                await self._team_event(
                    db,
                    run.owner,
                    "run_finalized",
                    run.id,
                    {"complete": False, "reason": "gap_timeout"},
                )
                settled += 1
        return settled

    async def events(
        self, owner: str, run_id: str, after: int = 0, limit: int = 1000
    ) -> list[RunTraceEvent]:
        async with self.ledger.transaction() as db:
            await self._load_run(db, owner, run_id)
            cursor = await db.execute(
                "SELECT payload FROM run_trace_events WHERE owner=? AND run_id=? "
                "AND sequence>? ORDER BY sequence LIMIT ?",
                (owner, run_id, after, limit),
            )
            return [RunTraceEvent.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def append_feedback(
        self, owner: str, run_id: str, feedback: TaskFeedback
    ) -> TaskFeedback:
        async with self.ledger.transaction() as db:
            run = await self._load_run(db, owner, run_id)
            if not run.sealed:
                raise TeamError("RUN_NOT_SEALED", "执行记录尚未封存，暂不能追加反馈", 409)
            if feedback.run_id != run_id or feedback.owner != owner:
                raise TeamError("FEEDBACK_SCOPE", "反馈与执行记录不匹配", 422)
            if feedback.skill_id:
                known = {
                    str(item.get("skill_id"))
                    for item in [*run.used_skills, *run.approved_skills]
                    if item.get("skill_id")
                }
                if feedback.skill_id not in known:
                    raise TeamError(
                        "FEEDBACK_SKILL_MISMATCH", "反馈引用的 Skill 不在该执行记录中", 422
                    )
            await db.execute(
                "INSERT INTO task_feedback VALUES (?,?,?,?)",
                (owner, feedback.id, run_id, feedback.model_dump_json()),
            )
            run.feedback_ids.append(feedback.id)
            await self._write_run(db, run)
            await self._insert_outbox_tx(
                db, owner, run_id, "feedback", {"feedback_id": feedback.id}
            )
            await self._team_event(
                db, owner, "feedback_added", run_id, {"feedback_id": feedback.id}
            )
            return feedback

    async def feedbacks(self, owner: str, run_id: str) -> list[TaskFeedback]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM task_feedback WHERE owner=? AND run_id=? ORDER BY rowid",
                (owner, run_id),
            )
            return [TaskFeedback.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def feedback(self, owner: str, feedback_id: str) -> TaskFeedback:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM task_feedback WHERE owner=? AND id=?",
                (owner, feedback_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise TeamError("FEEDBACK_NOT_FOUND", "反馈不存在或当前用户无权访问", 404)
            return TaskFeedback.model_validate_json(row[0])

    async def _insert_outbox_tx(
        self,
        db: aiosqlite.Connection,
        owner: str,
        run_id: str,
        kind: str,
        payload: dict[str, Any],
    ) -> int:
        cursor = await db.execute(
            "INSERT INTO learning_outbox(owner,run_id,kind,payload,status,created_at) "
            "VALUES (?,?,?,?, 'pending', ?)",
            (owner, run_id, kind, json.dumps(payload, ensure_ascii=False), utc_now()),
        )
        assert cursor.lastrowid is not None
        return int(cursor.lastrowid)

    async def outbox_pending(self, limit: int = 100) -> list[OutboxEvent]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT * FROM learning_outbox WHERE status='pending' ORDER BY cursor LIMIT ?",
                (limit,),
            )
            return [
                OutboxEvent(
                    cursor=row["cursor"],
                    owner=row["owner"],
                    run_id=row["run_id"],
                    kind=row["kind"],
                    payload=json.loads(row["payload"]),
                    status=row["status"],
                    created_at=row["created_at"],
                )
                for row in await cursor.fetchall()
            ]

    async def record_signals(self, signals: list[dict[str, Any]]) -> list[int]:
        cursors: list[int] = []
        async with self.ledger.transaction() as db:
            for signal in signals:
                await db.execute(
                    "INSERT OR IGNORE INTO learning_signals(owner,source_key,skill_id,"
                    "release_id,run_id,kind,signature,payload,job_id,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,NULL,?)",
                    (
                        signal["owner"],
                        signal["source_key"],
                        signal["skill_id"],
                        signal["release_id"],
                        signal["run_id"],
                        signal["kind"],
                        signal["signature"],
                        json.dumps(signal.get("payload", {}), ensure_ascii=False),
                        utc_now(),
                    ),
                )
                cursor = await db.execute(
                    "SELECT cursor FROM learning_signals WHERE owner=? AND source_key=?",
                    (signal["owner"], signal["source_key"]),
                )
                row = await cursor.fetchone()
                assert row is not None
                cursors.append(int(row[0]))
        return cursors

    async def unlinked_signals(
        self, owner: str, skill_id: str, release_id: str, signature: str
    ) -> list[dict[str, Any]]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT * FROM learning_signals WHERE owner=? AND skill_id=? AND release_id=? "
                "AND signature=? AND job_id IS NULL ORDER BY cursor",
                (owner, skill_id, release_id, signature),
            )
            return [
                {
                    "cursor": row["cursor"],
                    "owner": row["owner"],
                    "skill_id": row["skill_id"],
                    "release_id": row["release_id"],
                    "run_id": row["run_id"],
                    "kind": row["kind"],
                    "signature": row["signature"],
                    "payload": json.loads(row["payload"]),
                }
                for row in await cursor.fetchall()
            ]

    async def commit_learning_job(
        self,
        job: LearningJob,
        signal_cursors: list[int],
        processed_cursors: list[int],
    ) -> tuple[LearningJob, bool]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM learning_jobs WHERE owner=? AND fingerprint=?",
                (job.owner, job.input_fingerprint),
            )
            row = await cursor.fetchone()
            if row is not None:
                existing = LearningJob.model_validate_json(row[0])
                actual, created = existing, False
            else:
                await db.execute(
                    "INSERT INTO learning_jobs VALUES (?,?,?,?,?)",
                    (
                        job.owner,
                        job.id,
                        job.input_fingerprint,
                        job.status,
                        job.model_dump_json(),
                    ),
                )
                actual, created = job, True
                await self._team_event(
                    db,
                    job.owner,
                    "learning_job_created",
                    job.id,
                    {"skill_id": job.skill_id, "trigger": job.trigger_kind},
                )
            for signal_cursor in signal_cursors:
                await db.execute(
                    "UPDATE learning_signals SET job_id=? WHERE owner=? AND cursor=?",
                    (actual.id, job.owner, signal_cursor),
                )
            for outbox_cursor in processed_cursors:
                await db.execute(
                    "UPDATE learning_outbox SET status='processed' WHERE cursor=?",
                    (outbox_cursor,),
                )
            return actual, created

    async def archive_outbox(self, processed_cursors: list[int]) -> None:
        async with self.ledger.transaction() as db:
            for outbox_cursor in processed_cursors:
                await db.execute(
                    "UPDATE learning_outbox SET status='processed' WHERE cursor=?",
                    (outbox_cursor,),
                )

    # ---------------------------------------------------------------- 学习任务与候选

    async def job(self, owner: str, job_id: str) -> LearningJob:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM learning_jobs WHERE owner=? AND id=?", (owner, job_id)
            )
            row = await cursor.fetchone()
            if row is None:
                raise TeamError("LEARNING_JOB_NOT_FOUND", "学习任务不存在或无权访问", 404)
            return LearningJob.model_validate_json(row[0])

    async def jobs(self, owner: str, limit: int = 200) -> list[LearningJob]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM learning_jobs WHERE owner=? ORDER BY rowid DESC LIMIT ?",
                (owner, limit),
            )
            return [LearningJob.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def pending_jobs(self, limit: int = 100) -> list[LearningJob]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM learning_jobs WHERE status='queued' ORDER BY rowid LIMIT ?",
                (limit,),
            )
            return [LearningJob.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def save_job(self, job: LearningJob) -> LearningJob:
        updated = job.model_copy(update={"updated_at": utc_now()})
        async with self.ledger.transaction() as db:
            await db.execute(
                "UPDATE learning_jobs SET status=?, payload=? WHERE owner=? AND id=?",
                (updated.status, updated.model_dump_json(), updated.owner, updated.id),
            )
            return updated

    async def recover_running_jobs(self) -> int:
        recovered = 0
        async with self.ledger.transaction() as db:
            cursor = await db.execute("SELECT payload FROM learning_jobs WHERE status='running'")
            for row in await cursor.fetchall():
                job = LearningJob.model_validate_json(row[0])
                job.status = "queued"
                job.updated_at = utc_now()
                await db.execute(
                    "UPDATE learning_jobs SET status='queued', payload=? WHERE owner=? AND id=?",
                    (job.model_dump_json(), job.owner, job.id),
                )
                recovered += 1
        return recovered

    async def candidate(self, owner: str, candidate_id: str) -> SkillCandidate:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_candidates WHERE owner=? AND id=?",
                (owner, candidate_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise TeamError("CANDIDATE_NOT_FOUND", "候选不存在或当前用户无权访问", 404)
            return SkillCandidate.model_validate_json(row[0])

    async def candidates(
        self,
        owner: str,
        *,
        skill_id: str | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[SkillCandidate]:
        query = "SELECT payload FROM skill_candidates WHERE owner=?"
        args: list[Any] = [owner]
        if skill_id:
            query += " AND skill_id=?"
            args.append(skill_id)
        if status:
            query += " AND status=?"
            args.append(status)
        query += " ORDER BY rowid DESC LIMIT ?"
        args.append(limit)
        async with self.ledger.transaction() as db:
            cursor = await db.execute(query, args)
            return [SkillCandidate.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def open_candidate(
        self, owner: str, skill_id: str, base_release_id: str
    ) -> SkillCandidate | None:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_candidates WHERE owner=? AND skill_id=? "
                "AND base_release_id=? AND status IN "
                "('draft','validation_failed','awaiting_review','needs_remerge') "
                "ORDER BY rowid DESC LIMIT 1",
                (owner, skill_id, base_release_id),
            )
            row = await cursor.fetchone()
            return SkillCandidate.model_validate_json(row[0]) if row else None

    async def save_candidate(self, candidate: SkillCandidate) -> SkillCandidate:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_candidates WHERE owner=? AND id=?",
                (candidate.owner, candidate.id),
            )
            row = await cursor.fetchone()
            current = SkillCandidate.model_validate_json(row[0]) if row else None
            if current is not None and current.revision != candidate.revision:
                raise TeamError("STALE_CANDIDATE", "候选已变化，请刷新后重试", 409)
            if current is None and candidate.revision != 1:
                raise TeamError("STALE_CANDIDATE", "候选版本不一致", 409)
            updated = candidate.model_copy(
                update={
                    "revision": (current.revision + 1) if current else 1,
                    "created_at": current.created_at if current else candidate.created_at,
                    "updated_at": utc_now(),
                }
            )
            await db.execute(
                "INSERT INTO skill_candidates VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(owner,id) DO UPDATE SET skill_id=excluded.skill_id, "
                "base_release_id=excluded.base_release_id, status=excluded.status, "
                "payload=excluded.payload",
                (
                    updated.owner,
                    updated.id,
                    updated.skill_id,
                    updated.base_release_id,
                    updated.status,
                    updated.model_dump_json(),
                ),
            )
            await self._team_event(
                db,
                updated.owner,
                "candidate_changed",
                updated.id,
                {"skill_id": updated.skill_id, "status": updated.status},
            )
            return updated

    # ---------------------------------------------------------------- 版本、绑定与分发

    async def skill_state(self, owner: str, skill_id: str) -> SkillState:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_states WHERE owner=? AND skill_id=?",
                (owner, skill_id),
            )
            row = await cursor.fetchone()
            if row is None:
                return SkillState(owner=owner, skill_id=skill_id)
            return SkillState.model_validate_json(row[0])

    async def save_skill_state(self, state: SkillState) -> SkillState:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_states WHERE owner=? AND skill_id=?",
                (state.owner, state.skill_id),
            )
            row = await cursor.fetchone()
            current = SkillState.model_validate_json(row[0]) if row else None
            if current is not None and current.revision != state.revision:
                raise TeamError("STALE_CONFIG", "Skill 发布状态已变化，请刷新后重试", 409)
            updated = state.model_copy(
                update={
                    "revision": (current.revision + 1) if current else 1,
                    "updated_at": utc_now(),
                }
            )
            await db.execute(
                "INSERT INTO skill_states VALUES (?,?,?) "
                "ON CONFLICT(owner,skill_id) DO UPDATE SET payload=excluded.payload",
                (updated.owner, updated.skill_id, updated.model_dump_json()),
            )
            await self._team_event(
                db,
                updated.owner,
                "skill_state_changed",
                updated.skill_id,
                {
                    "publication_policy": updated.publication_policy,
                    "paused": updated.paused,
                    "current_release_id": updated.current_release_id,
                },
            )
            return updated

    async def release(self, owner: str, release_id: str) -> SkillRelease:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_releases WHERE owner=? AND id=?",
                (owner, release_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise TeamError("RELEASE_NOT_FOUND", "发布版本不存在或当前用户无权访问", 404)
            return SkillRelease.model_validate_json(row[0])

    async def releases(self, owner: str, skill_id: str) -> list[SkillRelease]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_releases WHERE owner=? AND skill_id=? ORDER BY version",
                (owner, skill_id),
            )
            return [SkillRelease.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def next_release_version(self, owner: str, skill_id: str) -> int:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM skill_releases "
                "WHERE owner=? AND skill_id=?",
                (owner, skill_id),
            )
            row = await cursor.fetchone()
            assert row is not None
            return int(row[0])

    async def commit_release(
        self,
        release: SkillRelease,
        state: SkillState,
        *,
        expected_current_release_id: str | None,
        bindings: list[SkillBinding],
        new_jobs: list[DeliveryJob],
        superseded_job_ids: list[str],
        candidate: SkillCandidate | None = None,
        event_kind: str = "skill_released",
        event_data: dict[str, Any] | None = None,
    ) -> tuple[SkillRelease, SkillState, SkillCandidate | None]:
        """切换当前版本、创建分发任务并记录事件在同一事务完成。"""
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_states WHERE owner=? AND skill_id=?",
                (release.owner, release.skill_id),
            )
            row = await cursor.fetchone()
            current_state = (
                SkillState.model_validate_json(row[0])
                if row
                else SkillState(owner=release.owner, skill_id=release.skill_id)
            )
            if current_state.current_release_id != expected_current_release_id:
                raise TeamError(
                    "STALE_RELEASE", "Skill 当前版本已变化，请基于最新版本重新合并", 409
                )
            cursor = await db.execute(
                "SELECT 1 FROM skill_releases WHERE owner=? AND skill_id=? AND version=?",
                (release.owner, release.skill_id, release.version),
            )
            if await cursor.fetchone():
                raise TeamError("RELEASE_VERSION_CONFLICT", "发布版本号已存在", 409)
            await db.execute(
                "INSERT INTO skill_releases VALUES (?,?,?,?,?)",
                (
                    release.owner,
                    release.id,
                    release.skill_id,
                    release.version,
                    release.model_dump_json(),
                ),
            )
            updated_state = state.model_copy(
                update={
                    "current_release_id": release.id,
                    "revision": current_state.revision + 1,
                    "updated_at": utc_now(),
                }
            )
            await db.execute(
                "INSERT INTO skill_states VALUES (?,?,?) "
                "ON CONFLICT(owner,skill_id) DO UPDATE SET payload=excluded.payload",
                (updated_state.owner, updated_state.skill_id, updated_state.model_dump_json()),
            )
            for binding in bindings:
                existing_cursor = await db.execute(
                    "SELECT payload FROM skill_bindings WHERE owner=? AND id=?",
                    (binding.owner, binding.id),
                )
                existing_row = await existing_cursor.fetchone()
                if existing_row is None:
                    await db.execute(
                        "INSERT INTO skill_bindings VALUES (?,?,?,?,?)",
                        (
                            binding.owner,
                            binding.id,
                            binding.installation_id,
                            binding.skill_id,
                            binding.model_dump_json(),
                        ),
                    )
                else:
                    existing = SkillBinding.model_validate_json(existing_row[0])
                    updated_binding = binding.model_copy(
                        update={
                            "revision": existing.revision + 1,
                            "created_at": existing.created_at,
                            "updated_at": utc_now(),
                        }
                    )
                    await db.execute(
                        "UPDATE skill_bindings SET payload=? WHERE owner=? AND id=?",
                        (
                            updated_binding.model_dump_json(),
                            updated_binding.owner,
                            updated_binding.id,
                        ),
                    )
            for job_id in superseded_job_ids:
                await db.execute(
                    "UPDATE delivery_jobs SET payload=json_set(payload,'$.status','superseded',"
                    "'$.updated_at',?) WHERE owner=? AND id=?",
                    (utc_now(), release.owner, job_id),
                )
            for job in new_jobs:
                await db.execute(
                    "INSERT INTO delivery_jobs VALUES (?,?,?,?,?,?)",
                    (
                        job.owner,
                        job.id,
                        job.binding_id,
                        job.installation_id,
                        job.release_id,
                        job.model_dump_json(),
                    ),
                )
            updated_candidate: SkillCandidate | None = None
            if candidate is not None:
                candidate_cursor = await db.execute(
                    "SELECT payload FROM skill_candidates WHERE owner=? AND id=?",
                    (candidate.owner, candidate.id),
                )
                candidate_row = await candidate_cursor.fetchone()
                current_candidate = (
                    SkillCandidate.model_validate_json(candidate_row[0]) if candidate_row else None
                )
                if (
                    current_candidate is not None
                    and current_candidate.revision != candidate.revision
                ):
                    raise TeamError("STALE_CANDIDATE", "候选已变化，请刷新后重试", 409)
                updated_candidate = candidate.model_copy(
                    update={
                        "revision": (current_candidate.revision + 1) if current_candidate else 1,
                        "created_at": current_candidate.created_at
                        if current_candidate
                        else candidate.created_at,
                        "updated_at": utc_now(),
                    }
                )
                await db.execute(
                    "INSERT INTO skill_candidates VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(owner,id) DO UPDATE SET status=excluded.status, "
                    "payload=excluded.payload",
                    (
                        updated_candidate.owner,
                        updated_candidate.id,
                        updated_candidate.skill_id,
                        updated_candidate.base_release_id,
                        updated_candidate.status,
                        updated_candidate.model_dump_json(),
                    ),
                )
            await self._team_event(
                db,
                release.owner,
                event_kind,
                release.skill_id,
                {
                    "release_id": release.id,
                    "version": release.version,
                    "origin": release.origin,
                    **(event_data or {}),
                },
            )
            return release, updated_state, updated_candidate

    async def binding(self, owner: str, binding_id: str) -> SkillBinding:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_bindings WHERE owner=? AND id=?",
                (owner, binding_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise TeamError("BINDING_NOT_FOUND", "安装关系不存在或当前用户无权访问", 404)
            return SkillBinding.model_validate_json(row[0])

    async def bindings(
        self,
        owner: str,
        *,
        installation_id: str | None = None,
        skill_id: str | None = None,
    ) -> list[SkillBinding]:
        query = "SELECT payload FROM skill_bindings WHERE owner=?"
        args: list[Any] = [owner]
        if installation_id:
            query += " AND installation_id=?"
            args.append(installation_id)
        if skill_id:
            query += " AND skill_id=?"
            args.append(skill_id)
        query += " ORDER BY rowid"
        async with self.ledger.transaction() as db:
            cursor = await db.execute(query, args)
            return [SkillBinding.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def binding_by_key(
        self, owner: str, installation_id: str, skill_id: str
    ) -> SkillBinding | None:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_bindings WHERE owner=? AND installation_id=? "
                "AND skill_id=?",
                (owner, installation_id, skill_id),
            )
            row = await cursor.fetchone()
            return SkillBinding.model_validate_json(row[0]) if row else None

    async def save_binding(self, binding: SkillBinding) -> SkillBinding:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM skill_bindings WHERE owner=? AND id=?",
                (binding.owner, binding.id),
            )
            row = await cursor.fetchone()
            current = SkillBinding.model_validate_json(row[0]) if row else None
            if current is not None and current.revision != binding.revision:
                raise TeamError("STALE_CONFIG", "安装关系已变化，请刷新后重试", 409)
            cursor = await db.execute(
                "SELECT id FROM skill_bindings WHERE owner=? AND installation_id=? AND skill_id=?",
                (binding.owner, binding.installation_id, binding.skill_id),
            )
            existing_key = await cursor.fetchone()
            if existing_key is not None and existing_key[0] != binding.id:
                raise TeamError("BINDING_EXISTS", "该实例已绑定这个 Skill", 409)
            updated = binding.model_copy(
                update={
                    "revision": (current.revision + 1) if current else 1,
                    "created_at": current.created_at if current else binding.created_at,
                    "updated_at": utc_now(),
                }
            )
            await db.execute(
                "INSERT INTO skill_bindings VALUES (?,?,?,?,?) "
                "ON CONFLICT(owner,id) DO UPDATE SET installation_id=excluded.installation_id, "
                "skill_id=excluded.skill_id, payload=excluded.payload",
                (
                    updated.owner,
                    updated.id,
                    updated.installation_id,
                    updated.skill_id,
                    updated.model_dump_json(),
                ),
            )
            await self._team_event(
                db,
                updated.owner,
                "binding_changed",
                updated.id,
                {
                    "skill_id": updated.skill_id,
                    "installation_id": updated.installation_id,
                    "sync_status": updated.sync_status,
                },
            )
            return updated

    async def delivery_job(self, owner: str, job_id: str) -> DeliveryJob:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM delivery_jobs WHERE owner=? AND id=?",
                (owner, job_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise TeamError("DELIVERY_NOT_FOUND", "分发任务不存在或当前用户无权访问", 404)
            return DeliveryJob.model_validate_json(row[0])

    async def delivery_jobs(
        self,
        owner: str,
        *,
        installation_id: str | None = None,
        binding_id: str | None = None,
        limit: int = 500,
    ) -> list[DeliveryJob]:
        query = "SELECT payload FROM delivery_jobs WHERE owner=?"
        args: list[Any] = [owner]
        if installation_id:
            query += " AND installation_id=?"
            args.append(installation_id)
        if binding_id:
            query += " AND binding_id=?"
            args.append(binding_id)
        query += " ORDER BY rowid DESC LIMIT ?"
        args.append(limit)
        async with self.ledger.transaction() as db:
            cursor = await db.execute(query, args)
            return [DeliveryJob.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def save_delivery_job(self, job: DeliveryJob) -> DeliveryJob:
        updated = job.model_copy(update={"updated_at": utc_now()})
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM delivery_jobs WHERE owner=? AND id=?",
                (job.owner, job.id),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.execute(
                    "INSERT INTO delivery_jobs VALUES (?,?,?,?,?,?)",
                    (
                        updated.owner,
                        updated.id,
                        updated.binding_id,
                        updated.installation_id,
                        updated.release_id,
                        updated.model_dump_json(),
                    ),
                )
            else:
                previous = DeliveryJob.model_validate_json(row[0])
                await db.execute(
                    "UPDATE delivery_jobs SET payload=? WHERE owner=? AND id=?",
                    (updated.model_dump_json(), updated.owner, updated.id),
                )
                if previous.status != updated.status:
                    await self._team_event(
                        db,
                        updated.owner,
                        "delivery_changed",
                        updated.id,
                        {"status": updated.status, "binding_id": updated.binding_id},
                    )
            return updated

    async def release_for_content_tx(
        self,
        db: aiosqlite.Connection,
        owner: str,
        skill_id: str,
        content_hash: str,
    ) -> SkillRelease | None:
        cursor = await db.execute(
            "SELECT payload FROM skill_releases WHERE owner=? AND skill_id=? ORDER BY version DESC",
            (owner, skill_id),
        )
        for row in await cursor.fetchall():
            release = SkillRelease.model_validate_json(row[0])
            if release.content_hash == content_hash:
                return release
        return None

    # ---------------------------------------------------------------- 内部运行终态

    async def record_terminal_run_tx(
        self,
        db: aiosqlite.Connection,
        run: ExternalRun,
        events: list[RunTraceEvent],
        outbox_payload: dict[str, Any],
    ) -> None:
        """供员工任务终态事务调用：运行、事件与 outbox 同一事务写入。"""
        await db.execute(
            "INSERT OR REPLACE INTO external_runs VALUES (?,?,?,?,?,?)",
            (
                run.owner,
                run.id,
                run.installation_id,
                run.agent_id,
                run.status,
                run.model_dump_json(),
            ),
        )
        for event in events:
            cleaned = self._clean_event(event)
            stored = self._event_for_storage(cleaned)
            await db.execute(
                "INSERT OR IGNORE INTO run_trace_events VALUES (?,?,?,?,?,?)",
                (
                    run.owner,
                    run.id,
                    stored.event_id,
                    stored.sequence,
                    stored.kind,
                    stored.model_dump_json(),
                ),
            )
        await self._insert_outbox_tx(db, run.owner, run.id, "run_terminal", outbox_payload)
        await self._team_event(
            db,
            run.owner,
            "run_created",
            run.id,
            {"installation_id": run.installation_id, "origin": run.origin, "terminal": True},
        )
