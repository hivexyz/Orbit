"""团队配置与派单使用现有 SQLite 账本，修改与事件在同一事务提交。"""

import json
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import aiosqlite

from orbit.domain.harness import TERMINAL_TURNS, AgentDefinition, SessionRecord, digest, identifier
from orbit.domain.models import Principal, utc_now
from orbit.domain.orchestration import ExecutionCheckpoint, ExecutionProgress, TaskBudgetState
from orbit.domain.team import (
    JOB_TERMINAL,
    AssetKind,
    AssetRecord,
    TeamError,
    TeamEvent,
    TeamJob,
)
from orbit.storage.sessions import SessionStore
from orbit.storage.sqlite import TaskStore


class TeamStore:
    def __init__(self, ledger: TaskStore) -> None:
        self.ledger = ledger
        self.terminal_hook: Callable[[aiosqlite.Connection, TeamJob], Awaitable[None]] | None = None

    async def initialize(self) -> None:
        statements = [
            "CREATE TABLE IF NOT EXISTS team_assets ("
            "owner TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, revision INTEGER NOT NULL, "
            "payload TEXT NOT NULL, PRIMARY KEY(owner,kind,id))",
            "CREATE TABLE IF NOT EXISTS team_asset_versions ("
            "owner TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, revision INTEGER NOT NULL, "
            "payload TEXT NOT NULL, PRIMARY KEY(owner,kind,id,revision))",
            "CREATE TABLE IF NOT EXISTS team_jobs ("
            "owner TEXT NOT NULL, id TEXT NOT NULL, request_id TEXT NOT NULL, "
            "request_hash TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(owner,id), "
            "UNIQUE(owner,request_id))",
            "CREATE TABLE IF NOT EXISTS team_events ("
            "cursor INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, kind TEXT NOT NULL, "
            "subject_id TEXT NOT NULL, data TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS team_events_owner ON team_events(owner,cursor)",
            "CREATE TABLE IF NOT EXISTS team_receipts ("
            "owner TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, "
            "PRIMARY KEY(owner,key))",
        ]
        async with self.ledger.transaction() as db:
            for statement in statements:
                await db.execute(statement)

    async def assets(self, owner: str, kind: AssetKind) -> list[AssetRecord]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_assets WHERE owner=? AND kind=? ORDER BY rowid",
                (owner, kind),
            )
            return [AssetRecord.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def asset(
        self, owner: str, kind: AssetKind, asset_id: str, revision: int | None = None
    ) -> AssetRecord:
        async with self.ledger.transaction() as db:
            table = "team_assets" if revision is None else "team_asset_versions"
            args: tuple[Any, ...] = (owner, kind, asset_id)
            query = f"SELECT payload FROM {table} WHERE owner=? AND kind=? AND id=?"
            if revision is not None:
                query += " AND revision=?"
                args += (revision,)
            cursor = await db.execute(query, args)
            row = await cursor.fetchone()
            if not row:
                raise TeamError("ASSET_NOT_FOUND", "配置不存在或当前用户无权访问", 404)
            return AssetRecord.model_validate_json(row[0])

    async def save_asset(
        self,
        owner: str,
        kind: AssetKind,
        data: dict[str, Any],
        *,
        asset_id: str | None = None,
        expected_revision: int | None = None,
        enabled: bool | None = None,
    ) -> AssetRecord:
        asset_id = asset_id or identifier(kind)
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_assets WHERE owner=? AND kind=? AND id=?",
                (owner, kind, asset_id),
            )
            row = await cursor.fetchone()
            previous = AssetRecord.model_validate_json(row[0]) if row else None
            if (previous and expected_revision != previous.revision) or (
                not previous and expected_revision is not None
            ):
                raise TeamError("STALE_CONFIG", "配置已变化，请刷新后重试", 409)
            # 一个用户只有一个启用的个人入口，员工数量与个人身份分开管理。
            active = enabled if enabled is not None else previous.enabled if previous else True
            if kind == "agent" and active and data.get("personal"):
                cursor = await db.execute(
                    "SELECT id,payload FROM team_assets WHERE owner=? AND kind='agent' AND id<>?",
                    (owner, asset_id),
                )
                for existing in await cursor.fetchall():
                    other = AssetRecord.model_validate_json(existing[1])
                    if other.enabled and other.data.get("personal"):
                        raise TeamError("PERSONAL_EXISTS", "已有个人 Agent，请先停用原入口", 409)
            record = AssetRecord(
                id=asset_id,
                owner=owner,
                kind=kind,
                revision=previous.revision + 1 if previous else 1,
                enabled=active,
                data=data,
                created_at=previous.created_at if previous else utc_now(),
            )
            payload = record.model_dump_json()
            await db.execute(
                "INSERT INTO team_assets VALUES (?,?,?,?,?) ON CONFLICT(owner,kind,id) "
                "DO UPDATE SET revision=excluded.revision,payload=excluded.payload",
                (owner, kind, asset_id, record.revision, payload),
            )
            await db.execute(
                "INSERT INTO team_asset_versions VALUES (?,?,?,?,?)",
                (owner, kind, asset_id, record.revision, payload),
            )
            await db.execute(
                "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
                (
                    owner,
                    "config_changed",
                    asset_id,
                    json.dumps({"kind": kind, "revision": record.revision, "enabled": active}),
                    utc_now(),
                ),
            )
            return record

    async def delete_agent(
        self, owner: str, asset_id: str, expected_revision: int | None = None
    ) -> AssetRecord:
        """删除 Agent，并在同一事务内解除委派引用和接入实例绑定。"""
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_assets WHERE owner=? AND kind='agent' AND id=?",
                (owner, asset_id),
            )
            row = await cursor.fetchone()
            if not row:
                raise TeamError("ASSET_NOT_FOUND", "Agent 不存在或当前用户无权访问", 404)
            agent = AssetRecord.model_validate_json(row[0])
            if expected_revision is not None and agent.revision != expected_revision:
                raise TeamError("STALE_CONFIG", "配置已变化，请刷新后重试", 409)
            cursor = await db.execute(
                "SELECT COUNT(*) FROM team_jobs WHERE owner=? "
                "AND json_extract(payload,'$.agent_id')=? "
                "AND json_extract(payload,'$.status') NOT IN ('completed','failed','cancelled')",
                (owner, asset_id),
            )
            active = await cursor.fetchone()
            if active is not None and active[0]:
                raise TeamError("AGENT_BUSY", "该 Agent 仍有进行中的任务，请先取消或等待完成", 409)
            # 其他 Agent 的委派清单不能继续引用已删除员工，生成新版本而不是改写旧快照。
            cursor = await db.execute(
                "SELECT id,payload FROM team_assets WHERE owner=? AND kind='agent' AND id<>?",
                (owner, asset_id),
            )
            for other_id, payload in await cursor.fetchall():
                other = AssetRecord.model_validate_json(payload)
                delegates = list(other.data.get("delegates", []))
                if asset_id not in delegates:
                    continue
                data = dict(other.data)
                data["delegates"] = [item for item in delegates if item != asset_id]
                updated = other.model_copy(
                    update={
                        "revision": other.revision + 1,
                        "data": data,
                        "updated_at": utc_now(),
                    }
                )
                encoded = updated.model_dump_json()
                await db.execute(
                    "UPDATE team_assets SET revision=?, payload=? "
                    "WHERE owner=? AND kind='agent' AND id=?",
                    (updated.revision, encoded, owner, other_id),
                )
                await db.execute(
                    "INSERT INTO team_asset_versions VALUES (?,?,?,?,?)",
                    (owner, "agent", other_id, updated.revision, encoded),
                )
                await db.execute(
                    "INSERT INTO team_events(owner,kind,subject_id,data,created_at) "
                    "VALUES (?,?,?,?,?)",
                    (
                        owner,
                        "config_changed",
                        other_id,
                        json.dumps(
                            {
                                "kind": "agent",
                                "revision": updated.revision,
                                "enabled": updated.enabled,
                            }
                        ),
                        utc_now(),
                    ),
                )
            # 接入实例绑定在 Agent 上；删除员工时一并清理实例、令牌和安装关系，保留历史运行。
            cursor = await db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_installations'"
            )
            installation_ids: list[str] = []
            if await cursor.fetchone():
                cursor = await db.execute(
                    "SELECT id FROM agent_installations WHERE owner=? "
                    "AND json_extract(payload,'$.agent_id')=?",
                    (owner, asset_id),
                )
                installation_ids = [item[0] for item in await cursor.fetchall()]
                for installation_id in installation_ids:
                    await db.execute(
                        "DELETE FROM installation_tokens WHERE owner=? AND installation_id=?",
                        (owner, installation_id),
                    )
                    await db.execute(
                        "DELETE FROM installation_probes WHERE owner=? AND installation_id=?",
                        (owner, installation_id),
                    )
                    await db.execute(
                        "DELETE FROM skill_bindings WHERE owner=? AND installation_id=?",
                        (owner, installation_id),
                    )
                    await db.execute(
                        "DELETE FROM delivery_jobs WHERE owner=? AND installation_id=?",
                        (owner, installation_id),
                    )
                    await db.execute(
                        "DELETE FROM agent_installations WHERE owner=? AND id=?",
                        (owner, installation_id),
                    )
            await db.execute(
                "DELETE FROM team_assets WHERE owner=? AND kind='agent' AND id=?",
                (owner, asset_id),
            )
            await db.execute(
                "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
                (
                    owner,
                    "agent_deleted",
                    asset_id,
                    json.dumps(
                        {
                            "name": agent.data.get("name", ""),
                            "installations_removed": installation_ids,
                        },
                        ensure_ascii=False,
                    ),
                    utc_now(),
                ),
            )
            return agent

    async def create_job(self, job: TeamJob) -> tuple[TeamJob, bool]:
        request_hash = job.request_fingerprint or digest(
            {
                "agent_id": job.agent_id,
                "text": job.text,
                "inputs": job.inputs,
                "parent_id": job.parent_id,
                "kind": job.kind,
                "dependencies": job.dependencies,
            }
        )
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT request_hash,payload FROM team_jobs WHERE owner=? AND request_id=?",
                (job.owner, job.request_id),
            )
            row = await cursor.fetchone()
            if row:
                if row[0] != request_hash:
                    raise TeamError("REQUEST_CONFLICT", "相同请求 ID 的内容不同", 409)
                return TeamJob.model_validate_json(row[1]), False
            await db.execute(
                "INSERT INTO team_jobs VALUES (?,?,?,?,?)",
                (job.owner, job.id, job.request_id, request_hash, job.model_dump_json()),
            )
            await db.execute(
                "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
                (job.owner, "job_created", job.id, '{"status":"queued"}', utc_now()),
            )
            return job, True

    async def jobs(self, owner: str | None = None, limit: int = 200) -> list[TeamJob]:
        async with self.ledger.transaction() as db:
            query = "SELECT payload FROM team_jobs"
            args: tuple[Any, ...] = ()
            if owner is not None:
                query += " WHERE owner=?"
                args = (owner,)
            cursor = await db.execute(query + " ORDER BY rowid DESC LIMIT ?", (*args, limit))
            return [TeamJob.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def job(self, owner: str, job_id: str) -> TeamJob:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_jobs WHERE owner=? AND id=?", (owner, job_id)
            )
            row = await cursor.fetchone()
            if not row:
                raise TeamError("JOB_NOT_FOUND", "任务不存在或当前用户无权访问", 404)
            return TeamJob.model_validate_json(row[0])

    async def save_job(self, job: TeamJob, event: str = "job_changed") -> TeamJob:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_jobs WHERE owner=? AND id=?", (job.owner, job.id)
            )
            row = await cursor.fetchone()
            if not row:
                raise TeamError("JOB_NOT_FOUND", "任务不存在", 404)
            previous = TeamJob.model_validate_json(row[0])
            if previous.revision != job.revision:
                raise TeamError("STALE_JOB", "任务已变化，请重读状态", 409)
            updated = job.model_copy(update={"revision": job.revision + 1, "updated_at": utc_now()})
            await db.execute(
                "UPDATE team_jobs SET payload=? WHERE owner=? AND id=?",
                (updated.model_dump_json(), job.owner, job.id),
            )
            await db.execute(
                "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
                (
                    job.owner,
                    event,
                    job.id,
                    json.dumps({"status": updated.status, "revision": updated.revision}),
                    utc_now(),
                ),
            )
            # Orbit 自有运行的终态与待处理学习事件在同一事务提交。
            if (
                self.terminal_hook is not None
                and updated.status in JOB_TERMINAL
                and previous.status not in JOB_TERMINAL
            ):
                await self.terminal_hook(db, updated)
            return updated

    async def events(self, owner: str, after: int = 0, limit: int = 100) -> list[TeamEvent]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT * FROM team_events WHERE owner=? AND cursor>? ORDER BY cursor LIMIT ?",
                (owner, after, limit),
            )
            return [
                TeamEvent(
                    cursor=row["cursor"],
                    owner=row["owner"],
                    kind=row["kind"],
                    subject_id=row["subject_id"],
                    data=json.loads(row["data"]),
                    created_at=row["created_at"],
                )
                for row in await cursor.fetchall()
            ]

    async def pending(self) -> list[TeamJob]:
        """恢复扫描不使用页面分页上限，否则早期任务可能永远收不到结果。"""
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_jobs WHERE "
                "json_extract(payload,'$.status') NOT IN ('completed','failed','cancelled') "
                "OR json_extract(payload,'$.notified')=0 ORDER BY rowid"
            )
            return [TeamJob.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def related(
        self, owner: str, relation: Literal["parent_id", "root_id"], job_id: str
    ) -> list[TeamJob]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_jobs WHERE owner=? AND json_extract(payload,?)=? "
                "ORDER BY rowid",
                (owner, "$." + relation, job_id),
            )
            return [TeamJob.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def bind_session(
        self,
        job: TeamJob,
        definition: AgentDefinition,
        principal: Principal,
        sessions: SessionStore,
    ) -> TeamJob:
        """派单、会话和首轮一并提交，重启不会产生没有绑定的第二次执行。"""
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_jobs WHERE owner=? AND id=?", (job.owner, job.id)
            )
            row = await cursor.fetchone()
            current = TeamJob.model_validate_json(row[0]) if row else None
            if current is None or current.revision != job.revision or current.status != "queued":
                raise TeamError("STALE_JOB", "派单状态已变化", 409)
            if current.session_id:
                return current
            await db.execute(
                "INSERT OR IGNORE INTO harness_agents VALUES (?,?,?,?)",
                (
                    principal.name,
                    definition.name,
                    definition.model_dump_json(),
                    definition.fingerprint,
                ),
            )
            session = SessionRecord(
                id="session_" + digest([job.id, job.attempt])[:32],
                owner=principal.name,
                principal=principal,
                agent=definition,
            )
            anchor_session, anchor_turn = job.budget_session_id, job.budget_turn_id
            if job.root_id and job.root_id != job.id:
                cursor = await db.execute(
                    "SELECT payload FROM team_jobs WHERE owner=? AND id=?",
                    (job.owner, job.root_id),
                )
                root_row = await cursor.fetchone()
                if not root_row:
                    raise TeamError("ROOT_NOT_FOUND", "原任务不存在，不能单独执行员工任务")
                root = TeamJob.model_validate_json(root_row[0])
                anchor_session = root.budget_session_id or root.session_id
                anchor_turn = root.budget_turn_id or root.turn_id
            first_turn_id = identifier("turn")
            anchor_session = anchor_session or session.id
            anchor_turn = anchor_turn or first_turn_id
            session.root_session_id = anchor_session
            session.root_turn_id = anchor_turn
            await db.execute(
                "INSERT INTO harness_sessions VALUES (?,?,?,?)",
                (session.id, principal.name, 0, session.model_dump_json(exclude={"history"})),
            )
            turn = await sessions._accept_turn(
                db,
                session,
                f"work:{job.id}:{job.attempt}",
                job.text,
                job.inputs,
                turn_id=first_turn_id,
            )
            updated = job.model_copy(
                update={
                    "session_id": session.id,
                    "turn_id": turn.id,
                    "status": "running",
                    "revision": job.revision + 1,
                    "updated_at": utc_now(),
                    "budget_session_id": anchor_session,
                    "budget_turn_id": anchor_turn,
                }
            )
            await db.execute(
                "UPDATE team_jobs SET payload=? WHERE owner=? AND id=?",
                (updated.model_dump_json(), job.owner, job.id),
            )
            await db.execute(
                "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
                (job.owner, "job_started", job.id, '{"status":"running"}', utc_now()),
            )
            return updated

    async def deliver_result(self, child: TeamJob, sessions: SessionStore) -> TeamJob | None:
        """回执、父会话新轮次和派单状态原子推进，关闭结果重复投递的崩溃窗口。"""
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT payload FROM team_jobs WHERE owner=? AND id=?", (child.owner, child.id)
            )
            row = await cursor.fetchone()
            current = TeamJob.model_validate_json(row[0]) if row else None
            if not current or current.notified or current.revision != child.revision:
                return None
            parent = None
            if child.parent_id:
                cursor = await db.execute(
                    "SELECT payload FROM team_jobs WHERE owner=? AND id=?",
                    (child.owner, child.parent_id),
                )
                row = await cursor.fetchone()
                parent = TeamJob.model_validate_json(row[0]) if row else None
                if parent and parent.status not in {"completed", "failed", "cancelled"}:
                    if parent.status == "waiting_permission" or not parent.session_id:
                        return None
                    session = await sessions._get(db, parent.session_id, parent.owner)
                    if session.turn and session.turn.status not in TERMINAL_TURNS:
                        return None
                    artifact = child.artifact
                    artifact_meta = (
                        artifact.model_dump(mode="json", exclude={"summary"})
                        if artifact is not None
                        else None
                    )
                    turn = await sessions._accept_turn(
                        db,
                        session,
                        f"result:{child.id}:{child.attempt}",
                        "员工任务已返回。核对以下结果，继续原任务；不要重复派发已完成的工作。",
                        {
                            "task_id": child.id,
                            "status": child.status,
                            "output": child.output,
                            "error": child.error,
                            "artifact": artifact_meta,
                        },
                    )
                    parent.status, parent.turn_id = "running", turn.id
                    parent.waiting_for = None
                    # 子任务等待不应吃掉父任务的推理时间。每次结果送达都视为新阶段，
                    # 重新开始这一阶段的墙钟预算和失败预算窗口。
                    parent.budget_started_at = utc_now()
                    now = utc_now()
                    # 员工结果代表真实进展：为新一轮汇总开启新的失败预算窗口。
                    parent.budget_state = TaskBudgetState(failure_window_started_at=now)
                    child_name = (
                        child.snapshot.get("agent", {}).get("data", {}).get("name", child.agent_id)
                    )
                    last_sequence = parent.checkpoints[-1].sequence if parent.checkpoints else 0
                    sequence = max(
                        last_sequence + 1,
                        (parent.progress.event_count if parent.progress else 0) + 1,
                    )
                    message = f"已收到「{child_name}」的结果，正在继续汇总"
                    parent.progress = ExecutionProgress(
                        phase="aggregating",
                        message=message,
                        event_count=sequence,
                        updated_at=now,
                    )
                    parent.checkpoints = [
                        *parent.checkpoints[-31:],
                        ExecutionCheckpoint(
                            sequence=sequence,
                            attempt=parent.attempt,
                            phase="aggregating",
                            message=message,
                            created_at=now,
                        ),
                    ]
                    parent.revision += 1
                    parent.updated_at = utc_now()
                    await db.execute(
                        "UPDATE team_jobs SET payload=? WHERE owner=? AND id=?",
                        (parent.model_dump_json(), parent.owner, parent.id),
                    )
                else:
                    parent = None
            child.notified = True
            child.revision += 1
            await db.execute(
                "UPDATE team_jobs SET payload=? WHERE owner=? AND id=?",
                (child.model_dump_json(), child.owner, child.id),
            )
            await db.execute(
                "INSERT INTO team_events(owner,kind,subject_id,data,created_at) VALUES (?,?,?,?,?)",
                (
                    child.owner,
                    "result_delivered",
                    child.id,
                    json.dumps({"parent_id": child.parent_id}),
                    utc_now(),
                ),
            )
            return parent
