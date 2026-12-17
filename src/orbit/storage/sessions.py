"""会话账本：状态、追加历史、事件与幂等收据使用同一个 SQLite 事务。"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import aiosqlite

from orbit.domain.harness import (
    TERMINAL_TURNS,
    AgentDefinition,
    ChildReference,
    FamilyUsage,
    HarnessError,
    HarnessEvent,
    HistoryItem,
    SessionRecord,
    TurnLimits,
    TurnRecord,
    TurnStatus,
    digest,
    interrupt_calls,
    validate_request_key,
)
from orbit.domain.models import Principal, utc_now
from orbit.storage.sqlite import TaskStore


class SessionStore:
    """共享 TaskStore 的连接和进程锁，避免两个恢复器同时接管同一账本。"""

    def __init__(self, ledger: TaskStore, *, max_state_bytes: int = 4 * 1024 * 1024) -> None:
        self.ledger = ledger
        self.max_state_bytes = max_state_bytes

    async def initialize(self) -> None:
        statements = [
            "CREATE TABLE IF NOT EXISTS harness_schema (version INTEGER NOT NULL)",
            "CREATE TABLE IF NOT EXISTS harness_agents (owner TEXT NOT NULL, name TEXT NOT NULL, "
            "definition TEXT NOT NULL, fingerprint TEXT NOT NULL, PRIMARY KEY(owner,name))",
            "CREATE TABLE IF NOT EXISTS harness_sessions (id TEXT PRIMARY KEY, "
            "owner TEXT NOT NULL, "
            "revision INTEGER NOT NULL, data TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS harness_session_owner ON harness_sessions(owner,id)",
            "CREATE TABLE IF NOT EXISTS harness_history (session_id TEXT NOT NULL REFERENCES "
            "harness_sessions(id) ON DELETE CASCADE, sequence INTEGER NOT NULL, "
            "data TEXT NOT NULL, "
            "PRIMARY KEY(session_id,sequence))",
            "CREATE TABLE IF NOT EXISTS harness_events (session_id TEXT NOT NULL REFERENCES "
            "harness_sessions(id) ON DELETE CASCADE, cursor INTEGER NOT NULL, data TEXT NOT NULL, "
            "PRIMARY KEY(session_id,cursor))",
            "CREATE TABLE IF NOT EXISTS harness_turns (session_id TEXT NOT NULL REFERENCES "
            "harness_sessions(id) ON DELETE CASCADE, id TEXT NOT NULL, "
            "submission_id TEXT NOT NULL, "
            "payload TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(session_id,id), "
            "UNIQUE(session_id,submission_id))",
            "CREATE TABLE IF NOT EXISTS harness_controls (session_id TEXT NOT NULL REFERENCES "
            "harness_sessions(id) ON DELETE CASCADE, request_id TEXT NOT NULL, "
            "payload TEXT NOT NULL, "
            "PRIMARY KEY(session_id,request_id))",
            "CREATE TABLE IF NOT EXISTS harness_memories (owner TEXT NOT NULL, "
            "agent TEXT NOT NULL, "
            "key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(owner,agent,key))",
            "CREATE TABLE IF NOT EXISTS harness_family_usage (root_id TEXT NOT NULL REFERENCES "
            "harness_sessions(id) ON DELETE CASCADE, turn_id TEXT NOT NULL, data TEXT NOT NULL, "
            "PRIMARY KEY(root_id,turn_id))",
        ]
        async with self.ledger.transaction() as db:
            for statement in statements:
                await db.execute(statement)
            cursor = await db.execute("SELECT version FROM harness_schema")
            rows = list(await cursor.fetchall())
            if not rows:
                await db.execute("INSERT INTO harness_schema VALUES (1)")
            elif len(rows) != 1 or rows[0][0] != 1:
                raise HarnessError("SCHEMA_VERSION", "不支持这个会话账本版本")

    async def update(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        mutation: Callable[[SessionRecord], tuple[str, dict[str, Any]] | None],
    ) -> SessionRecord | None:
        # 结果提交在同一事务中重读并校验；mutation 必须是同步纯状态变换，不能重做外部操作。
        async with self.ledger.transaction() as db:
            session = await self._get(db, session_id, owner)
            if (
                not session.turn
                or session.turn.id != turn_id
                or session.turn.status in TERMINAL_TURNS
            ):
                return None
            change = mutation(session)
            if change is None:
                return None
            await self._save(db, session, change[0], change[1])
            return session

    async def register_agent(self, owner: str, definition: AgentDefinition) -> None:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT fingerprint FROM harness_agents WHERE owner=? AND name=?",
                (owner, definition.name),
            )
            row = await cursor.fetchone()
            if row:
                if row[0] != definition.fingerprint:
                    raise HarnessError("AGENT_CONFLICT", "同名 Agent 定义已改变，请使用新名称")
                return
            await db.execute(
                "INSERT INTO harness_agents VALUES (?,?,?,?)",
                (owner, definition.name, definition.model_dump_json(), definition.fingerprint),
            )

    async def create(self, principal: Principal, definition: AgentDefinition) -> SessionRecord:
        await self.register_agent(principal.name, definition)
        session = SessionRecord(
            owner=principal.name,
            principal=principal.model_copy(deep=True),
            agent=definition.model_copy(deep=True),
        )
        if definition.memory:
            session.memories = await self.memories(principal.name, definition.name)
        async with self.ledger.transaction() as db:
            await db.execute(
                "INSERT INTO harness_sessions VALUES (?,?,?,?)",
                (session.id, session.owner, 0, session.model_dump_json(exclude={"history"})),
            )
            await self._event(db, session, "session_created", {"agent": definition.name})
        return session

    async def memories(self, owner: str, agent: str) -> dict[str, str]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT key,value FROM harness_memories WHERE owner=? AND agent=?", (owner, agent)
            )
            return {row[0]: row[1] for row in await cursor.fetchall()}

    async def save_memory(self, owner: str, agent: str, key: str, value: str) -> None:
        if not 1 <= len(key) <= 64 or not 1 <= len(value) <= 2000:
            raise ValueError("记忆键或内容超过大小上限")
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM harness_memories WHERE owner=? AND agent=?", (owner, agent)
            )
            row = await cursor.fetchone()
            assert row is not None
            if row[0] >= 32:
                cursor = await db.execute(
                    "SELECT 1 FROM harness_memories WHERE owner=? AND agent=? AND key=?",
                    (owner, agent, key),
                )
                if not await cursor.fetchone():
                    raise HarnessError("MEMORY_LIMIT", "当前 Agent 的记忆条目达到上限")
            await db.execute(
                "INSERT INTO harness_memories VALUES (?,?,?,?) "
                "ON CONFLICT(owner,agent,key) DO UPDATE SET value=excluded.value",
                (owner, agent, key, self.ledger.redactor.text(value)),
            )

    async def agent_definition(self, owner: str, name: str) -> AgentDefinition:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT definition FROM harness_agents WHERE owner=? AND name=?", (owner, name)
            )
            row = await cursor.fetchone()
            if row is None:
                raise HarnessError("AGENT_NOT_FOUND", "Agent 不存在")
            return AgentDefinition.model_validate_json(row[0])

    async def history(
        self,
        session_id: str,
        owner: str,
        after: int = 0,
        limit: int = 100,
    ) -> list[HistoryItem]:
        if after < 0 or not 1 <= limit <= 100:
            raise ValueError("历史游标或分页大小无效")
        async with self.ledger.transaction() as db:
            await self._get(db, session_id, owner)
            cursor = await db.execute(
                "SELECT data FROM harness_history WHERE session_id=? AND sequence>? "
                "ORDER BY sequence LIMIT ?",
                (session_id, after, limit),
            )
            return [HistoryItem.model_validate_json(row[0]) for row in await cursor.fetchall()]

    @staticmethod
    async def _get(db: aiosqlite.Connection, session_id: str, owner: str) -> SessionRecord:
        cursor = await db.execute(
            "SELECT data FROM harness_sessions WHERE id=? AND owner=?", (session_id, owner)
        )
        row = await cursor.fetchone()
        if row is None:
            raise HarnessError("SESSION_NOT_FOUND", "会话不存在")
        session = SessionRecord.model_validate_json(row[0])
        cursor = await db.execute(
            "SELECT data FROM harness_history WHERE session_id=? ORDER BY sequence", (session_id,)
        )
        session.history = [
            HistoryItem.model_validate_json(item[0]) for item in await cursor.fetchall()
        ]
        return session

    async def get(self, session_id: str, owner: str) -> SessionRecord:
        async with self.ledger.transaction() as db:
            return await self._get(db, session_id, owner)

    async def list_sessions(self, owner: str, limit: int = 100) -> list[SessionRecord]:
        if not 1 <= limit <= 100:
            raise ValueError("会话分页大小必须是 1–100")
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT data FROM harness_sessions WHERE owner=? ORDER BY id DESC LIMIT ?",
                (owner, limit),
            )
            return [SessionRecord.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def submit(
        self,
        session_id: str,
        owner: str,
        submission_id: str,
        text: str,
        inputs: dict[str, Any],
    ) -> tuple[TurnRecord, bool]:
        if not text.strip() or len(text) > 32000 or "\x00" in text:
            raise ValueError("轮次文本必须非空且不超过 32000 字符")
        validate_request_key(submission_id)
        payload = digest({"text": text, "inputs": inputs})
        async with self.ledger.transaction() as db:
            session = await self._get(db, session_id, owner)
            cursor = await db.execute(
                "SELECT payload,data FROM harness_turns WHERE session_id=? AND submission_id=?",
                (session_id, submission_id),
            )
            row = await cursor.fetchone()
            if row:
                if row[0] != payload:
                    raise HarnessError("IDEMPOTENCY_CONFLICT", "相同提交 ID 对应不同内容")
                return TurnRecord.model_validate_json(row[1]), False
            if session.closed:
                raise HarnessError("SESSION_CLOSED", "会话已关闭")
            if session.turn and session.turn.status not in TERMINAL_TURNS:
                raise HarnessError("SESSION_BUSY", "当前轮次尚未结束")
            return await self._accept_turn(db, session, submission_id, text, inputs), True

    async def _accept_turn(
        self,
        db: aiosqlite.Connection,
        session: SessionRecord,
        submission_id: str,
        text: str,
        inputs: dict[str, Any],
        *,
        turn_id: str | None = None,
    ) -> TurnRecord:
        validate_request_key(submission_id)
        cursor = await db.execute(
            "SELECT COUNT(*) FROM harness_sessions WHERE "
            "json_extract(data,'$.turn.status')='queued'"
        )
        count = await cursor.fetchone()
        assert count is not None
        if count[0] >= self.ledger.config.max_pending_tasks:
            raise HarnessError("QUEUE_FULL", "会话执行队列已满")
        turn = TurnRecord(submission_id=submission_id, text=text, inputs=inputs)
        if turn_id is not None:
            turn.id = turn_id
        session.turn = turn
        session.history.append(HistoryItem(turn_id=turn.id, kind="user", text=text, inputs=inputs))
        await db.execute(
            "INSERT INTO harness_turns VALUES (?,?,?,?,?)",
            (
                session.id,
                turn.id,
                submission_id,
                digest({"text": text, "inputs": inputs}),
                turn.model_dump_json(),
            ),
        )
        await self._save(db, session, "turn_queued", {"submission_id": submission_id})
        return turn

    async def create_child(
        self,
        parent_id: str,
        owner: str,
        turn_id: str,
        call_id: str,
        definition: AgentDefinition,
        text: str,
    ) -> tuple[SessionRecord, ChildReference]:
        async with self.ledger.transaction() as db:
            parent = await self._get(db, parent_id, owner)
            existing = next((child for child in parent.children if child.call_id == call_id), None)
            if existing:
                return await self._get(db, existing.session_id, owner), existing
            if (
                not parent.turn
                or parent.turn.id != turn_id
                or parent.turn.status != TurnStatus.EXECUTING
                or not parent.turn.queue
                or parent.turn.queue[0].id != call_id
            ):
                raise HarnessError("STALE_STATE", "父会话已经停止这个子任务创建动作")
            if len(parent.children) >= 8 or parent.depth >= 4:
                raise HarnessError("CHILD_LIMIT", "子任务数量或深度达到上限")
            child = SessionRecord(
                owner=owner,
                principal=parent.principal.model_copy(deep=True),
                agent=definition.model_copy(deep=True),
                parent_session_id=parent.id,
                depth=parent.depth + 1,
                root_session_id=parent.root_session_id or parent.id,
                root_turn_id=parent.root_turn_id or parent.turn.id,
            )
            await db.execute(
                "INSERT INTO harness_sessions VALUES (?,?,?,?)",
                (child.id, owner, 0, child.model_dump_json(exclude={"history"})),
            )
            await self._event(db, child, "session_created", {"parent_session_id": parent.id})
            turn = await self._accept_turn(
                db, child, "child:" + digest(call_id), text, {"parent_task": parent.turn.text}
            )
            reference = ChildReference(
                session_id=child.id, turn_id=turn.id, call_id=call_id, parent_turn_id=parent.turn.id
            )
            parent.children.append(reference)
            await self._save(db, parent, "child_created", reference.model_dump(mode="json"))
            return child, reference

    async def send_message(
        self,
        sender: SessionRecord,
        recipient_id: str,
        call_id: str,
        text: str,
    ) -> None:
        async with self.ledger.transaction() as db:
            recipient = await self._get(db, recipient_id, sender.owner)
            if not (
                recipient.id == sender.parent_session_id
                or recipient.parent_session_id == sender.id
                or sender.parent_session_id
                and recipient.parent_session_id == sender.parent_session_id
            ):
                raise HarnessError("MESSAGE_SCOPE", "只能向同一子任务关系内的会话发送消息")
            assert sender.turn is not None
            payload = digest({"recipient": recipient_id, "text": text})
            key = "message:" + digest({"turn": sender.turn.id, "call": call_id})
            if await self._seen(db, sender.id, key, payload):
                return
            await db.execute(
                "INSERT INTO harness_controls VALUES (?,?,?)", (sender.id, key, payload)
            )
            if recipient.turn is None:
                raise HarnessError("TURN_NOT_FOUND", "接收会话尚无轮次")
            recipient.history.append(
                HistoryItem(
                    turn_id=recipient.turn.id,
                    kind="notice",
                    text="message:" + sender.id + ":" + text,
                )
            )
            await self._save(db, recipient, "message_received", {"sender": sender.id, "text": text})

    async def claim_schedules(self, now: datetime | None = None) -> list[tuple[str, str, str]]:
        now = now or datetime.now(UTC)
        accepted: list[tuple[str, str, str]] = []
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT COUNT(*) FROM harness_sessions WHERE "
                "json_extract(data,'$.turn.status')='queued'"
            )
            count = await cursor.fetchone()
            assert count is not None
            capacity = self.ledger.config.max_pending_tasks - count[0]
            if capacity <= 0:
                return []
            cursor = await db.execute(
                "SELECT id,owner FROM harness_sessions WHERE "
                "json_array_length(data,'$.schedules') > 0"
            )
            for identity in await cursor.fetchall():
                session = await self._get(db, identity[0], identity[1])
                if session.closed or session.turn and session.turn.status not in TERMINAL_TURNS:
                    continue
                for schedule in session.schedules:
                    if (
                        not schedule.enabled
                        or schedule.runs >= schedule.max_runs
                        or datetime.fromisoformat(schedule.due_at) > now
                    ):
                        continue
                    if schedule.last_turn_id:
                        cursor = await db.execute(
                            "SELECT data FROM harness_turns WHERE session_id=? AND id=?",
                            (session.id, schedule.last_turn_id),
                        )
                        previous = await cursor.fetchone()
                        if (
                            previous is None
                            or TurnRecord.model_validate_json(previous[0]).status
                            != TurnStatus.COMPLETED
                        ):
                            schedule.enabled = False
                            schedule.pause_reason = "previous_run_not_completed"
                            await self._save(
                                db, session, "schedule_paused", {"schedule_id": schedule.id}
                            )
                            continue
                    schedule.runs += 1
                    if schedule.interval_seconds:
                        schedule.due_at = (
                            now + timedelta(seconds=schedule.interval_seconds)
                        ).isoformat()
                    if schedule.runs >= schedule.max_runs:
                        schedule.enabled = False
                    turn = await self._accept_turn(
                        db, session, f"schedule:{schedule.id}:{schedule.runs}", schedule.text, {}
                    )
                    schedule.last_turn_id = turn.id
                    await self._save(db, session, "schedule_fired", {"schedule_id": schedule.id})
                    accepted.append((session.id, session.owner, turn.id))
                    if len(accepted) >= capacity:
                        return accepted
                    break
        return accepted

    async def save(
        self,
        session: SessionRecord,
        kind: str,
        data: dict[str, Any],
        *,
        control: tuple[str, str] | None = None,
    ) -> bool:
        async with self.ledger.transaction() as db:
            if control:
                if await self._seen(db, session.id, control[0], control[1]):
                    return False
                await db.execute(
                    "INSERT INTO harness_controls VALUES (?,?,?)", (session.id, *control)
                )
            await self._save(db, session, kind, data)
            return True

    async def _save(
        self,
        db: aiosqlite.Connection,
        session: SessionRecord,
        kind: str,
        data: dict[str, Any],
    ) -> None:
        previous = await self._get(db, session.id, session.owner)
        if previous.revision != session.revision:
            raise HarnessError("STALE_STATE", "会话状态已改变，请重新读取")
        await self._charge_family(db, previous, session, kind)
        if previous.agent != session.agent or previous.principal != session.principal:
            raise HarnessError("IMMUTABLE_STATE", "会话定义和调用方不能在执行中替换")
        if (
            previous.parent_session_id,
            previous.root_session_id,
            previous.root_turn_id,
            previous.depth,
        ) != (
            session.parent_session_id,
            session.root_session_id,
            session.root_turn_id,
            session.depth,
        ):
            raise HarnessError("IMMUTABLE_STATE", "会话的父任务和共享预算归属不能替换")
        if session.history[: len(previous.history)] != previous.history:
            raise HarnessError("IMMUTABLE_HISTORY", "执行历史只能追加")
        session.updated_at = utc_now()
        snapshot = session.model_copy(update={"revision": session.revision + 1})
        serialized = snapshot.model_dump_json(exclude={"history"})
        if len(serialized.encode()) > self.max_state_bytes:
            raise HarnessError("SESSION_STATE_LIMIT", "会话运行状态超过大小上限")
        additions = session.history[len(previous.history) :]
        for index, item in enumerate(additions, start=len(previous.history) + 1):
            item.sequence = index
            raw = item.model_dump_json()
            if len(raw.encode()) > self.ledger.config.result_max_bytes:
                raise HarnessError("HISTORY_ITEM_LIMIT", "单条历史超过大小上限")
            await db.execute("INSERT INTO harness_history VALUES (?,?,?)", (session.id, index, raw))
        await db.execute(
            "UPDATE harness_sessions SET revision=?,data=? WHERE id=? AND revision=?",
            (snapshot.revision, serialized, session.id, session.revision),
        )
        if session.turn:
            await db.execute(
                "UPDATE harness_turns SET data=? WHERE session_id=? AND id=?",
                (session.turn.model_dump_json(), session.id, session.turn.id),
            )
        await self._event(db, snapshot, kind, data)
        session.revision = snapshot.revision

    async def _family(
        self,
        db: aiosqlite.Connection,
        session: SessionRecord,
    ) -> tuple[str, str, TurnLimits, FamilyUsage]:
        if not session.turn:
            raise HarnessError("TURN_NOT_FOUND", "会话尚无执行轮次")
        root_id, turn_id = (
            session.root_session_id or session.id,
            session.root_turn_id or session.turn.id,
        )
        root = await self._get(db, root_id, session.owner)
        cursor = await db.execute(
            "SELECT data FROM harness_family_usage WHERE root_id=? AND turn_id=?",
            (root_id, turn_id),
        )
        row = await cursor.fetchone()
        usage = FamilyUsage.model_validate_json(row[0]) if row else FamilyUsage()
        caps = self.ledger.config.harness_budget.model_dump()
        effective = root.agent.limits.model_copy(
            update={
                key: min(value, caps[key]) for key, value in root.agent.limits.model_dump().items()
            }
        )
        return root_id, turn_id, effective, usage

    async def family_budget(self, session: SessionRecord) -> tuple[TurnLimits, FamilyUsage]:
        async with self.ledger.transaction() as db:
            _, _, limits, usage = await self._family(db, session)
            return limits, usage

    async def _charge_family(
        self,
        db: aiosqlite.Connection,
        previous: SessionRecord,
        session: SessionRecord,
        kind: str,
    ) -> None:
        turn = session.turn
        if not turn:
            return
        root_id, turn_id, limits, usage = await self._family(db, session)
        if kind == "model_started":
            assert turn.usage.reservation is not None
            root_summary = session.id == root_id and turn.usage.summary_started
            if root_summary:
                if usage.summary_started:
                    raise HarnessError("FAMILY_SUMMARY_LIMIT", "根任务的收尾请求已经使用")
                usage.summary_started = True
            else:
                if usage.summary_started:
                    raise HarnessError("FAMILY_CLOSED", "根任务已经进入无工具收尾")
                if usage.model_calls >= limits.max_model_calls:
                    raise HarnessError("FAMILY_MODEL_LIMIT", "任务及子任务的共享模型调用预算耗尽")
                usage.model_calls += 1
            available = (
                limits.max_output_tokens - usage.output_tokens - usage.reserved_output_tokens
            )
            if not root_summary:
                available -= limits.summary_tokens
            if turn.usage.reservation.output_tokens > available:
                raise HarnessError("FAMILY_TOKEN_LIMIT", "任务及子任务的共享输出预算耗尽")
            usage.reserved_output_tokens += turn.usage.reservation.output_tokens
        elif kind in {"tool_started", "tool_retry_started"}:
            if usage.summary_started:
                raise HarnessError("FAMILY_CLOSED", "根任务已经进入无工具收尾")
            if usage.tool_calls >= limits.max_tool_calls:
                raise HarnessError("FAMILY_TOOL_LIMIT", "任务及子任务的共享工具预算耗尽")
            usage.tool_calls += 1
        old = previous.turn
        if old and old.id == turn.id and old.usage.reservation and not turn.usage.reservation:
            usage.reserved_output_tokens = max(
                0, usage.reserved_output_tokens - old.usage.reservation.output_tokens
            )
            usage.output_tokens += max(0, turn.usage.output_tokens - old.usage.output_tokens)
        await db.execute(
            "INSERT INTO harness_family_usage VALUES (?,?,?) "
            "ON CONFLICT(root_id,turn_id) DO UPDATE SET data=excluded.data",
            (root_id, turn_id, usage.model_dump_json()),
        )

    async def _event(
        self,
        db: aiosqlite.Connection,
        session: SessionRecord,
        kind: str,
        data: dict[str, Any],
    ) -> None:
        cursor = await db.execute(
            "SELECT COALESCE(MAX(cursor),0)+1 FROM harness_events WHERE session_id=?", (session.id,)
        )
        row = await cursor.fetchone()
        assert row is not None
        event = HarnessEvent(
            session_id=session.id,
            turn_id=session.turn.id if session.turn else None,
            cursor=row[0],
            kind=kind,
            data=self.ledger.redactor.redact(data),
        )
        if len(event.model_dump_json().encode()) > self.ledger.config.trace_payload_max_bytes:
            raise HarnessError("EVENT_LIMIT", "会话事件超过大小上限")
        await db.execute(
            "INSERT INTO harness_events VALUES (?,?,?)",
            (session.id, event.cursor, event.model_dump_json()),
        )

    @staticmethod
    async def _seen(db: aiosqlite.Connection, session_id: str, key: str, payload: str) -> bool:
        validate_request_key(key)
        cursor = await db.execute(
            "SELECT payload FROM harness_controls WHERE session_id=? AND request_id=?",
            (session_id, key),
        )
        row = await cursor.fetchone()
        if row and row[0] != payload:
            raise HarnessError("CONTROL_CONFLICT", "相同控制 ID 对应不同动作")
        return row is not None

    async def control_seen(self, session_id: str, owner: str, key: str, payload: str) -> bool:
        async with self.ledger.transaction() as db:
            await self._get(db, session_id, owner)
            return await self._seen(db, session_id, key, payload)

    async def get_turn(self, session_id: str, owner: str, turn_id: str) -> TurnRecord:
        async with self.ledger.transaction() as db:
            await self._get(db, session_id, owner)
            cursor = await db.execute(
                "SELECT data FROM harness_turns WHERE session_id=? AND id=?", (session_id, turn_id)
            )
            row = await cursor.fetchone()
            if row is None:
                raise HarnessError("TURN_NOT_FOUND", "轮次不存在")
            return TurnRecord.model_validate_json(row[0])

    async def events(
        self,
        session_id: str,
        owner: str,
        after: int = 0,
        limit: int = 100,
    ) -> list[HarnessEvent]:
        if after < 0 or not 1 <= limit <= 1000:
            raise ValueError("事件游标或分页大小无效")
        async with self.ledger.transaction() as db:
            await self._get(db, session_id, owner)
            cursor = await db.execute(
                "SELECT data FROM harness_events WHERE session_id=? AND cursor>? "
                "ORDER BY cursor LIMIT ?",
                (session_id, after, limit),
            )
            return [HarnessEvent.model_validate_json(row[0]) for row in await cursor.fetchall()]

    async def recover(self) -> list[tuple[str, str]]:
        runnable: list[tuple[str, str]] = []
        async with self.ledger.transaction() as db:
            cursor = await db.execute("SELECT id,owner FROM harness_sessions")
            identities = await cursor.fetchall()
            for identity in identities:
                session = await self._get(db, identity[0], identity[1])
                turn = session.turn
                if not turn or turn.status in TERMINAL_TURNS or session.closed:
                    continue
                if turn.status == TurnStatus.QUEUED:
                    runnable.append((session.id, session.owner))
                    continue
                if turn.status == TurnStatus.WAITING_CHILDREN:
                    continue
                if turn.status == TurnStatus.WAITING and any(
                    item.turn_id == turn.id and item.response is None and not item.obsolete
                    for item in session.interactions
                ):
                    continue
                unknown = interrupt_calls(session)
                turn.status = TurnStatus.INTERRUPTED
                turn.stop_reason = "runtime_restart"
                if turn.usage.reservation:
                    turn.usage.input_tokens += turn.usage.reservation.input_tokens
                    turn.usage.output_tokens += turn.usage.reservation.output_tokens
                    turn.usage.estimated_calls += 1
                    turn.usage.reservation = None
                await self._save(db, session, "turn_recovered", {"unknown_calls": unknown})
        return runnable

    async def append_event(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        kind: str,
        data: dict[str, Any],
    ) -> None:
        async with self.ledger.transaction() as db:
            session = await self._get(db, session_id, owner)
            if (
                session.turn
                and session.turn.id == turn_id
                and session.turn.status not in TERMINAL_TURNS
            ):
                await self._event(db, session, kind, data)

    async def waiting_parents(self) -> list[SessionRecord]:
        async with self.ledger.transaction() as db:
            cursor = await db.execute(
                "SELECT id,owner FROM harness_sessions WHERE "
                "json_extract(data,'$.turn.status')='waiting_children'"
            )
            return [await self._get(db, row[0], row[1]) for row in await cursor.fetchall()]
