"""接入组件本地持久化队列：串行序号、离线缓冲、降级标记与重传去重。"""

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CRITICAL_KINDS = frozenset(
    {
        "tool_started",
        "tool_finished",
        "tool_failed",
        "waiting",
        "waiting_resolved",
        "run_terminal",
        "session_ended",
        "collection_degraded",
    }
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


class LocalQueue:
    def __init__(
        self,
        state_dir: Path,
        *,
        max_events: int = 5000,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.state_dir = state_dir
        self.max_events = max_events
        self.max_bytes = max_bytes
        self.path = state_dir / "queue.sqlite3"
        self._connection: sqlite3.Connection | None = None

    def open(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        connection = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA busy_timeout=5000")
        self._connection = connection
        self._initialize()

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        if self._connection is None:
            raise RuntimeError("本地队列尚未打开")
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            yield self._connection
            self._connection.commit()
        except BaseException:
            self._connection.rollback()
            raise

    def _initialize(self) -> None:
        assert self._connection is not None
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                engine_session_id TEXT NOT NULL,
                engine_turn_id TEXT,
                goal TEXT NOT NULL,
                resumed_from_run_id TEXT,
                status TEXT NOT NULL DEFAULT 'active',
                waiting_for TEXT,
                server_registered INTEGER NOT NULL DEFAULT 0,
                last_sequence INTEGER NOT NULL DEFAULT 0,
                receipt_status TEXT,
                receipt_uploaded INTEGER NOT NULL DEFAULT 0,
                local_manifest TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS runs_session ON runs(engine_session_id, created_at);
            CREATE TABLE IF NOT EXISTS events (
                run_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                event_id TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                engine_session_id TEXT,
                engine_turn_id TEXT,
                call_id TEXT,
                payload TEXT NOT NULL,
                artifact_refs TEXT NOT NULL DEFAULT '[]',
                critical INTEGER NOT NULL DEFAULT 0,
                uploaded INTEGER NOT NULL DEFAULT 0,
                dropped INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(run_id, sequence)
            );
            CREATE INDEX IF NOT EXISTS events_pending
                ON events(uploaded, dropped, run_id, sequence);
            CREATE TABLE IF NOT EXISTS receipts (
                run_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                last_sequence INTEGER NOT NULL,
                uploaded INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                call_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS notifications (
                job_id TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )

    @staticmethod
    def _run(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["server_registered"] = bool(data["server_registered"])
        data["receipt_uploaded"] = bool(data["receipt_uploaded"])
        data["local_manifest"] = json.loads(data["local_manifest"] or "[]")
        return data

    @staticmethod
    def _event(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["payload"] = json.loads(data["payload"])
        data["artifact_refs"] = json.loads(data["artifact_refs"] or "[]")
        data["critical"] = bool(data["critical"])
        data["uploaded"] = bool(data["uploaded"])
        data["dropped"] = bool(data["dropped"])
        return data

    def run(self, run_id: str) -> dict[str, Any] | None:
        assert self._connection is not None
        row = self._connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def active_run_for_session(self, engine_session_id: str) -> dict[str, Any] | None:
        assert self._connection is not None
        row = self._connection.execute(
            "SELECT * FROM runs WHERE engine_session_id=? AND status IN ('active','waiting') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (engine_session_id,),
        ).fetchone()
        return self._run(row) if row else None

    def latest_run_for_session(self, engine_session_id: str) -> dict[str, Any] | None:
        assert self._connection is not None
        row = self._connection.execute(
            "SELECT * FROM runs WHERE engine_session_id=? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (engine_session_id,),
        ).fetchone()
        return self._run(row) if row else None

    def create_run(
        self,
        engine_session_id: str,
        goal: str,
        *,
        resumed_from_run_id: str | None = None,
        local_manifest: list[dict[str, Any]] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        run_id = run_id or "run_local_" + uuid.uuid4().hex
        with self._tx() as db:
            db.execute(
                "INSERT INTO runs(run_id,engine_session_id,goal,resumed_from_run_id,status,"
                "local_manifest,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    engine_session_id,
                    goal[:16000],
                    resumed_from_run_id,
                    "active",
                    json.dumps(local_manifest or [], ensure_ascii=False),
                    now,
                    now,
                ),
            )
        stored = self.run(run_id)
        assert stored is not None
        return stored

    def update_run(self, run_id: str, **fields: Any) -> dict[str, Any]:
        allowed = {"status", "waiting_for", "engine_turn_id", "goal"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if updates:
            updates["updated_at"] = utc_now()
            columns = ", ".join(f"{key}=?" for key in updates)
            with self._tx() as db:
                db.execute(
                    f"UPDATE runs SET {columns} WHERE run_id=?",
                    (*updates.values(), run_id),
                )
        stored = self.run(run_id)
        if stored is None:
            raise ValueError("本地运行不存在")
        return stored

    def active_runs(self) -> list[dict[str, Any]]:
        assert self._connection is not None
        rows = self._connection.execute(
            "SELECT * FROM runs WHERE status IN ('active','waiting') ORDER BY rowid"
        ).fetchall()
        return [self._run(row) for row in rows]

    def active_run_ids(self) -> list[str]:
        return [item["run_id"] for item in self.active_runs()]

    def unregistered_runs(self) -> list[dict[str, Any]]:
        assert self._connection is not None
        rows = self._connection.execute(
            "SELECT * FROM runs WHERE server_registered=0 ORDER BY rowid"
        ).fetchall()
        return [self._run(row) for row in rows]

    def mark_run_registered(self, run_id: str) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE runs SET server_registered=1, updated_at=? WHERE run_id=?",
                (utc_now(), run_id),
            )

    def _degraded(self, db: sqlite3.Connection) -> dict[str, Any]:
        row = db.execute("SELECT value FROM state WHERE key='degraded'").fetchone()
        return json.loads(row["value"]) if row else {"degraded": False, "dropped": 0}

    def _set_degraded(self, db: sqlite3.Connection, value: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO state(key,value) VALUES ('degraded',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(value, ensure_ascii=False),),
        )

    def append_event(
        self,
        run_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        engine_session_id: str | None = None,
        engine_turn_id: str | None = None,
        call_id: str | None = None,
        artifact_refs: list[dict[str, Any]] | None = None,
        occurred_at: str | None = None,
        critical: bool = False,
    ) -> dict[str, Any]:
        now = occurred_at or utc_now()
        event_id = "evt_" + uuid.uuid4().hex
        payload_json = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        critical = bool(critical or kind in CRITICAL_KINDS)
        with self._tx() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise ValueError("本地运行不存在")
            if row["receipt_status"]:
                raise ValueError("运行已经封存，不能再追加事件")
            sequence = int(row["last_sequence"]) + 1
            pending = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(payload)),0) FROM events "
                "WHERE uploaded=0 AND dropped=0"
            ).fetchone()
            count, size = int(pending[0]), int(pending[1])
            dropped_sequences: list[int] = []
            if count >= self.max_events or size + len(payload_json.encode()) >= self.max_bytes:
                degraded = self._degraded(db)
                # 优先丢弃同一运行最早的普通事件并留下显式降级标记；关键事件永不静默丢弃。
                candidates = db.execute(
                    "SELECT run_id,sequence,LENGTH(payload) FROM events "
                    "WHERE run_id=? AND uploaded=0 AND dropped=0 AND critical=0 "
                    "ORDER BY sequence LIMIT ?",
                    (run_id, max(1, count)),
                ).fetchall()
                for candidate in candidates:
                    if (
                        count < self.max_events
                        and size + len(payload_json.encode()) < self.max_bytes
                    ):
                        break
                    db.execute(
                        "UPDATE events SET dropped=1 WHERE run_id=? AND sequence=?",
                        (candidate["run_id"], candidate["sequence"]),
                    )
                    dropped_sequences.append(int(candidate["sequence"]))
                    count -= 1
                    size -= int(candidate[2])
                degraded["degraded"] = True
                degraded["dropped"] = int(degraded.get("dropped", 0)) + len(dropped_sequences)
                degraded["last_reason"] = "buffer_limit"
                degraded["updated_at"] = utc_now()
                self._set_degraded(db, degraded)
            db.execute(
                "INSERT INTO events(run_id,sequence,event_id,kind,occurred_at,engine_session_id,"
                "engine_turn_id,call_id,payload,artifact_refs,critical) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    sequence,
                    event_id,
                    kind,
                    now,
                    engine_session_id or row["engine_session_id"],
                    engine_turn_id,
                    call_id,
                    payload_json,
                    json.dumps(artifact_refs or [], ensure_ascii=False),
                    1 if critical else 0,
                ),
            )
            last_sequence = sequence
            if dropped_sequences or (critical and count >= self.max_events):
                last_sequence += 1
                db.execute(
                    "INSERT INTO events(run_id,sequence,event_id,kind,occurred_at,"
                    "engine_session_id,engine_turn_id,call_id,payload,artifact_refs,critical) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                    (
                        run_id,
                        last_sequence,
                        "evt_" + uuid.uuid4().hex,
                        "collection_degraded",
                        utc_now(),
                        engine_session_id or row["engine_session_id"],
                        None,
                        None,
                        json.dumps(
                            {
                                "reason": "buffer_limit",
                                "dropped_sequences": dropped_sequences,
                            },
                            ensure_ascii=False,
                        ),
                        "[]",
                    ),
                )
            db.execute(
                "UPDATE runs SET last_sequence=?, updated_at=? WHERE run_id=?",
                (last_sequence, utc_now(), run_id),
            )
        stored = self.event_by_id(event_id)
        assert stored is not None
        return stored

    def event_by_id(self, event_id: str) -> dict[str, Any] | None:
        assert self._connection is not None
        row = self._connection.execute(
            "SELECT * FROM events WHERE event_id=?", (event_id,)
        ).fetchone()
        return self._event(row) if row else None

    def events_for_run(self, run_id: str) -> list[dict[str, Any]]:
        assert self._connection is not None
        rows = self._connection.execute(
            "SELECT * FROM events WHERE run_id=? ORDER BY sequence", (run_id,)
        ).fetchall()
        return [self._event(row) for row in rows]

    def pending_events(self, limit: int = 100) -> list[dict[str, Any]]:
        assert self._connection is not None
        rows = self._connection.execute(
            "SELECT * FROM events WHERE uploaded=0 AND dropped=0 ORDER BY run_id, sequence LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._event(row) for row in rows]

    def has_pending_events(self, run_id: str) -> bool:
        assert self._connection is not None
        row = self._connection.execute(
            "SELECT 1 FROM events WHERE run_id=? AND uploaded=0 AND dropped=0 LIMIT 1",
            (run_id,),
        ).fetchone()
        return row is not None

    def mark_events_uploaded(self, event_ids: list[str]) -> None:
        if not event_ids:
            return
        with self._tx() as db:
            for event_id in event_ids:
                db.execute("UPDATE events SET uploaded=1 WHERE event_id=?", (event_id,))

    def set_receipt(
        self,
        run_id: str,
        *,
        status: str,
        reason: str | None = None,
        summary: str | None = None,
        used_skills: list[dict[str, Any]] | None = None,
        verification: dict[str, Any] | None = None,
        occurred_at: str | None = None,
    ) -> dict[str, Any]:
        with self._tx() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise ValueError("本地运行不存在")
            existing = db.execute(
                "SELECT payload FROM receipts WHERE run_id=?", (run_id,)
            ).fetchone()
            if existing is not None:
                return json.loads(existing["payload"])
            last_sequence = int(row["last_sequence"])
            if last_sequence < 1:
                raise ValueError("运行没有事件，不能形成终态回执")
            receipt = {
                "status": status,
                "last_sequence": last_sequence,
                "occurred_at": occurred_at or utc_now(),
                "summary": summary,
                "reason": reason,
                "used_skills": used_skills or [],
                "verification": verification or {},
                "artifact_refs": [],
                "usage": {},
            }
            db.execute(
                "INSERT INTO receipts(run_id,payload,last_sequence,created_at) VALUES (?,?,?,?)",
                (run_id, json.dumps(receipt, ensure_ascii=False), last_sequence, utc_now()),
            )
            db.execute(
                "UPDATE runs SET status=?, waiting_for=NULL, receipt_status=?, updated_at=? "
                "WHERE run_id=?",
                (status, status, utc_now(), run_id),
            )
            return receipt

    def pending_receipts(self, limit: int = 50) -> list[dict[str, Any]]:
        assert self._connection is not None
        rows = self._connection.execute(
            "SELECT r.run_id, r.payload, r.last_sequence FROM receipts r "
            "WHERE r.uploaded=0 ORDER BY r.rowid LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "last_sequence": int(row["last_sequence"]),
                "payload": json.loads(row["payload"]),
            }
            for row in rows
        ]

    def mark_receipt_uploaded(self, run_id: str) -> None:
        with self._tx() as db:
            db.execute("UPDATE receipts SET uploaded=1 WHERE run_id=?", (run_id,))
            db.execute(
                "UPDATE runs SET receipt_uploaded=1, updated_at=? WHERE run_id=?",
                (utc_now(), run_id),
            )

    def record_pending_call(self, run_id: str, tool_name: str, call_id: str) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO pending_calls(run_id,tool_name,call_id,created_at) VALUES (?,?,?,?)",
                (run_id, tool_name, call_id, utc_now()),
            )

    def pop_pending_call(self, run_id: str, tool_name: str) -> str | None:
        with self._tx() as db:
            row = db.execute(
                "SELECT id,call_id FROM pending_calls WHERE run_id=? AND tool_name=? "
                "ORDER BY id DESC LIMIT 1",
                (run_id, tool_name),
            ).fetchone()
            if row is None:
                return None
            db.execute("DELETE FROM pending_calls WHERE id=?", (row["id"],))
            return str(row["call_id"])

    def set_state(self, key: str, value: Any) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO state(key,value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )

    def get_state(self, key: str, default: Any = None) -> Any:
        assert self._connection is not None
        row = self._connection.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def record_notifications(self, items: list[dict[str, Any]]) -> None:
        with self._tx() as db:
            for item in items:
                job_id = str(item.get("job_id") or "")
                if not job_id:
                    continue
                db.execute(
                    "INSERT INTO notifications(job_id,payload,created_at) VALUES (?,?,?) "
                    "ON CONFLICT(job_id) DO UPDATE SET payload=excluded.payload",
                    (job_id, json.dumps(item, ensure_ascii=False), utc_now()),
                )

    def list_notifications(self) -> list[dict[str, Any]]:
        assert self._connection is not None
        rows = self._connection.execute(
            "SELECT payload FROM notifications ORDER BY rowid"
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def status(self) -> dict[str, Any]:
        assert self._connection is not None
        events = self._connection.execute(
            "SELECT "
            "SUM(CASE WHEN uploaded=0 AND dropped=0 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN dropped=1 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN uploaded=1 AND dropped=0 THEN 1 ELSE 0 END) FROM events"
        ).fetchone()
        runs = self._connection.execute(
            "SELECT "
            "SUM(CASE WHEN status IN ('active','waiting') THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN server_registered=0 THEN 1 ELSE 0 END) FROM runs"
        ).fetchone()
        receipts = self._connection.execute(
            "SELECT COUNT(*) FROM receipts WHERE uploaded=0"
        ).fetchone()
        notifications = self._connection.execute("SELECT COUNT(*) FROM notifications").fetchone()
        degraded = self._degraded(self._connection)
        return {
            "pending_events": int(events[0] or 0),
            "dropped_events": int(events[1] or 0),
            "uploaded_events": int(events[2] or 0),
            "active_runs": int(runs[0] or 0),
            "unregistered_runs": int(runs[1] or 0),
            "pending_receipts": int(receipts[0] or 0),
            "notifications": int(notifications[0] or 0),
            "degraded": bool(degraded.get("degraded", False)),
            "degraded_detail": degraded,
            "queue_path": str(self.path),
        }
