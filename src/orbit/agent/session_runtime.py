"""持久化 Agent 循环；审批停车、执行准入和结果提交均不依赖可恢复的 Python 栈。"""

import asyncio
import json
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

from orbit.agent.session_context import generation_request
from orbit.agent.session_dispatch import PreparedCall, SessionDispatcher
from orbit.domain.harness import (
    TERMINAL_TURNS,
    ApprovalGrant,
    Generation,
    GenerationRequest,
    HarnessError,
    HistoryItem,
    Interaction,
    QueuedCall,
    SessionRecord,
    TurnLimits,
    TurnStatus,
    digest,
    interrupt_calls,
)
from orbit.domain.models import ModelUsage, Principal, ToolResult
from orbit.domain.session_ports import SessionStorage
from orbit.domain.tokens import estimate_tokens
from orbit.llm.base import PlanningError
from orbit.llm.session import (
    AvailableSessionModel,
    MeteredSessionModel,
    SessionModel,
    StreamingSessionModel,
)
from orbit.security.exceptions import AccessDenied
from orbit.tools.callback import ToolInvocation


class SessionRuntime:
    def __init__(
        self,
        store: SessionStorage,
        model: SessionModel,
        dispatcher: SessionDispatcher,
        *,
        principal_resolver: Callable[[str], Principal] | None = None,
        max_context_tokens: int = 24576,
    ) -> None:
        self.store = store
        self.model = model
        self.dispatcher = dispatcher
        self.principal_resolver = principal_resolver
        self.max_context_tokens = max_context_tokens
        self.admission_check: Callable[[], bool] | None = None
        self.limit_caps: Callable[[], TurnLimits] | None = None
        self._segment: ContextVar[tuple[str, float, float] | None] = ContextVar(
            "orbit_session_segment", default=None
        )

    def limits(self, session: SessionRecord) -> TurnLimits:
        if not self.limit_caps:
            return session.agent.limits
        caps = self.limit_caps().model_dump()
        return session.agent.limits.model_copy(
            update={
                key: min(value, caps[key])
                for key, value in session.agent.limits.model_dump().items()
            }
        )

    def principal(self, session: SessionRecord) -> Principal:
        try:
            return (
                self.principal_resolver(session.owner)
                if self.principal_resolver
                else session.principal
            )
        except AccessDenied as exc:
            raise HarnessError("PERMISSION_DENIED", "当前调用方已被撤销") from exc

    async def drive(self, session_id: str, owner: str) -> None:
        started = time.monotonic()
        session = await self.store.get(session_id, owner)
        if not session.turn:
            return
        token = self._segment.set((session.turn.id, started, session.turn.usage.elapsed_seconds))
        try:
            await self._drive(session_id, owner)
        finally:
            self._segment.reset(token)

    async def _save(
        self,
        session: SessionRecord,
        kind: str,
        data: dict[str, Any],
        *,
        control: tuple[str, str] | None = None,
    ) -> bool:
        segment = self._segment.get()
        if segment and session.turn and session.turn.id == segment[0]:
            session.turn.usage.elapsed_seconds = max(
                session.turn.usage.elapsed_seconds, segment[2] + time.monotonic() - segment[1]
            )
        if session.turn and kind in {
            "model_started",
            "model_completed",
            "model_failed",
            "tool_finished",
            "tool_retry_started",
            "turn_completed",
        }:
            data = {**data, "usage": session.turn.usage.model_dump(mode="json")}
        return await self.store.save(session, kind, data, control=control)

    async def _drive(self, session_id: str, owner: str) -> None:
        while True:
            session = await self.store.get(session_id, owner)
            turn = session.turn
            if (
                session.closed
                or not turn
                or turn.status in TERMINAL_TURNS
                or turn.status == TurnStatus.WAITING
                or turn.status == TurnStatus.WAITING_CHILDREN
            ):
                return
            try:
                if self.admission_check and not self.admission_check():
                    return
                if turn.status == TurnStatus.QUEUED:
                    turn.status = TurnStatus.RUNNING
                    await self._save(session, "turn_started", {})
                if turn.usage.elapsed_seconds >= self.limits(session).timeout_seconds:
                    await self._finish(session, TurnStatus.FAILED, "time_limit")
                    return
                if turn.stop_reason and turn.queue:
                    turn.queue.clear()
                    await self._save(session, "budget_queue_discarded", {})
                if turn.queue:
                    if not await self._tool(session):
                        return
                else:
                    if not await self._model(session):
                        return
            except HarnessError as exc:
                if exc.code == "STALE_STATE":
                    # 控制请求先提交时重读状态，不能用旧快照越过取消或撤销。
                    continue
                current = await self.store.get(session_id, owner)
                if (
                    exc.code in {"FAMILY_MODEL_LIMIT", "FAMILY_TOKEN_LIMIT", "FAMILY_TOOL_LIMIT"}
                    and current.turn
                    and current.turn.status not in TERMINAL_TURNS
                    and not current.root_session_id
                    and not current.turn.usage.summary_started
                ):
                    current.turn.stop_reason = exc.code.lower()
                    current.turn.queue.clear()
                    await self._save(current, "shared_budget_exhausted", {"code": exc.code})
                    continue
                if current.turn and current.turn.status not in TERMINAL_TURNS:
                    await self._finish(current, TurnStatus.FAILED, exc.code)
                return

    def _generation_request(
        self, session: SessionRecord, summary: bool, shared_usage: dict
    ) -> GenerationRequest:
        return generation_request(
            session,
            self.dispatcher.catalog(session, self.principal(session)),
            self.max_context_tokens,
            summary_only=summary,
            input_estimate=self.model.input_estimate
            if isinstance(self.model, MeteredSessionModel)
            else None,
            extra_context={"shared_usage": shared_usage},
            effective_limits=self.limits(session),
        )

    async def _model(self, session: SessionRecord) -> bool:
        turn = session.turn
        assert turn is not None
        if isinstance(self.model, AvailableSessionModel) and not self.model.available():
            await self._finish(session, TurnStatus.FAILED, "MODEL_REQUIRED")
            return False
        limits = self.limits(session)
        shared_limits, shared = await self.store.family_budget(session)
        is_root = not session.root_session_id or session.root_session_id == session.id
        shared_reason = (
            "family_model_limit"
            if shared.model_calls >= shared_limits.max_model_calls
            else "family_token_limit"
            if shared.output_tokens
            + shared.reserved_output_tokens
            + shared_limits.summary_tokens
            + 128
            > shared_limits.max_output_tokens
            else "family_closed"
            if shared.summary_started
            else None
        )
        if shared_reason and not is_root:
            await self._finish(session, TurnStatus.FAILED, shared_reason)
            return False
        reason = (
            turn.stop_reason
            or (
                "model_call_limit"
                if turn.usage.model_calls >= limits.max_model_calls
                else "output_token_limit"
                if turn.usage.output_tokens + limits.summary_tokens + 128 > limits.max_output_tokens
                else "error_limit"
                if turn.usage.errors >= limits.max_errors
                else "no_progress_limit"
                if turn.no_progress_calls >= limits.max_no_progress_calls
                else None
            )
            or shared_reason
        )
        summary = reason is not None
        if summary and turn.usage.summary_started:
            await self._finish(session, TurnStatus.FAILED, reason or "budget_limit")
            return False
        request = self._generation_request(session, summary, shared.model_dump())
        available = (
            shared_limits.max_output_tokens - shared.output_tokens - shared.reserved_output_tokens
        )
        if not (summary and is_root):
            available -= shared_limits.summary_tokens
        if available < 1:
            await self._finish(session, TurnStatus.FAILED, "family_token_limit")
            return False
        request.max_output_tokens = min(request.max_output_tokens, available)
        if summary:
            turn.usage.summary_started = True
            turn.stop_reason = reason
        turn.usage.model_calls += 1
        turn.usage.reservation = ModelUsage(
            input_tokens=self.model.input_estimate(request)
            if isinstance(self.model, MeteredSessionModel)
            else estimate_tokens(request.model_dump()) + 128,
            output_tokens=request.max_output_tokens,
            estimated=True,
        )
        await self._save(session, "model_started", {"summary_only": summary})
        started = time.monotonic()
        generation: Generation | None = None
        failure: str | None = None
        fatal = False
        try:
            async with asyncio.timeout(limits.timeout_seconds - turn.usage.elapsed_seconds):
                if isinstance(self.model, StreamingSessionModel):
                    async for chunk in self.model.stream(request):
                        if chunk.generation:
                            generation = chunk.generation
                        elif chunk.text:
                            await self.store.append_event(
                                session.id,
                                session.owner,
                                turn.id,
                                chunk.kind,
                                {"text": chunk.text, "attempt": turn.usage.model_calls},
                            )
                    if generation is None:
                        failure = "MODEL_PROTOCOL_ERROR"
                else:
                    generation = await self.model.generate(request)
        except PlanningError as exc:
            failure = exc.code
            fatal = (
                exc.code == "MODEL_REQUIRED"
                or exc.code == "MODEL_TRANSPORT_ERROR"
                and not exc.retryable
            )
        except TimeoutError:
            failure = "MODEL_TIMEOUT"
        except asyncio.CancelledError:
            raise
        except Exception:
            failure = "MODEL_ERROR"
        continuing = False

        def accept(current: SessionRecord) -> tuple[str, dict[str, Any]] | None:
            nonlocal continuing
            active = current.turn
            if (
                not active
                or active.id != turn.id
                or active.usage.reservation is None
                or active.usage.model_calls != turn.usage.model_calls
            ):
                return None
            active.usage.elapsed_seconds += time.monotonic() - started
            segment = self._segment.get()
            if segment and segment[0] == active.id:
                active.usage.elapsed_seconds = max(
                    active.usage.elapsed_seconds, segment[2] + time.monotonic() - segment[1]
                )
            reservation = active.usage.reservation
            charge = generation.usage if generation and generation.usage else reservation
            active.usage.reservation = None
            active.usage.input_tokens += charge.input_tokens
            active.usage.output_tokens += charge.output_tokens
            active.usage.estimated_calls += int(charge.estimated)

            def emit(
                kind: str, data: dict[str, Any], proceed: bool = False
            ) -> tuple[str, dict[str, Any]]:
                nonlocal continuing
                continuing = proceed
                return kind, {**data, "usage": active.usage.model_dump(mode="json")}

            def finish(status: TurnStatus, why: str) -> tuple[str, dict[str, Any]]:
                active.status, active.stop_reason = status, why
                return emit("turn_completed", {"status": status.value, "reason": why})

            def reject(code: str) -> tuple[str, dict[str, Any]]:
                active.usage.errors += 1
                current.history.append(HistoryItem(turn_id=turn.id, kind="notice", text=code))
                return emit("model_rejected", {"code": code}, True)

            if failure:
                active.usage.errors += 1
                current.history.append(HistoryItem(turn_id=turn.id, kind="notice", text=failure))
                if summary or fatal:
                    return finish(TurnStatus.FAILED, reason or failure)
                return emit("model_failed", {"code": failure}, True)
            assert generation is not None
            if active.usage.output_tokens > limits.max_output_tokens:
                return finish(TurnStatus.FAILED, "output_token_limit")
            try:
                json.dumps(
                    [action.model_dump(mode="python") for action in generation.actions],
                    allow_nan=False,
                )
            except (TypeError, ValueError):
                return reject("INVALID_ACTION_JSON")
            generation.text = (
                self.dispatcher.redactor.text(generation.text) if generation.text else None
            )
            for action in generation.actions:
                if action.answer:
                    action.answer = self.dispatcher.redactor.text(action.answer)
            if any(
                self.dispatcher.redactor.redact(action.arguments) != action.arguments
                for action in generation.actions
            ):
                return reject("MODEL_CREDENTIAL_ARGUMENTS")
            previous_ids = {item.call_id for item in current.history if item.call_id}
            if generation.call_ids and (
                len(generation.call_ids) != len(generation.actions)
                or len(set(generation.call_ids)) != len(generation.call_ids)
                or previous_ids.intersection(generation.call_ids)
            ):
                return reject("DUPLICATE_CALL_ID")
            finals = [action for action in generation.actions if action.kind == "final"]
            if finals and len(generation.actions) != 1:
                return reject("INVALID_ACTION_BATCH")
            if summary:
                active.final_output = finals[0].answer if finals else generation.text
                current.history.append(
                    HistoryItem(turn_id=turn.id, kind="assistant", text=active.final_output)
                )
                return finish(TurnStatus.FAILED, reason or "budget_limit")
            if finals or not generation.actions:
                active.final_output = finals[0].answer if finals else generation.text
                current.history.append(
                    HistoryItem(turn_id=turn.id, kind="assistant", text=active.final_output)
                )
                if not active.final_output or generation.finish_reason == "length":
                    return reject("EMPTY_OR_TRUNCATED_OUTPUT")
                protected = any(
                    item.turn_id == turn.id
                    and item.result
                    and item.result.error
                    and item.result.error.code
                    in {"TOOL_OUTCOME_UNKNOWN", "PERMISSION_DENIED", "APPROVAL_DENIED"}
                    for item in current.history
                )
                completed = (not finals or finals[0].completed) and not protected
                return finish(
                    TurnStatus.COMPLETED if completed else TurnStatus.FAILED,
                    "unresolved_tools" if protected else "completed" if completed else "partial",
                )
            active.queue = [
                QueuedCall(action=action, id=generation.call_ids[index])
                if generation.call_ids
                else QueuedCall(action=action)
                for index, action in enumerate(generation.actions)
            ]
            current.history.append(
                HistoryItem(
                    turn_id=turn.id,
                    kind="assistant",
                    text=generation.text,
                    calls=[call.model_copy(deep=True) for call in active.queue],
                )
            )
            return emit("model_completed", {"queued_calls": len(active.queue)}, True)

        committed = await self.store.update(session.id, session.owner, turn.id, accept)
        return committed is not None and continuing

    async def _tool(self, session: SessionRecord) -> bool:
        turn = session.turn
        assert turn is not None
        call = turn.queue[0]
        shared_limits, shared = await self.store.family_budget(session)
        if (
            shared.summary_started
            or shared.tool_calls >= shared_limits.max_tool_calls
            or shared.output_tokens > shared_limits.max_output_tokens
        ):
            for queued in turn.queue:
                session.history.append(
                    HistoryItem(
                        turn_id=turn.id,
                        kind="tool",
                        call_id=queued.id,
                        action=queued.action,
                        result=ToolResult.failure(
                            "TOOL_NOT_EXECUTED", "共享预算耗尽，动作没有执行"
                        ),
                    )
                )
            turn.queue.clear()
            turn.stop_reason = (
                "family_tool_limit"
                if shared.tool_calls >= shared_limits.max_tool_calls
                else "family_token_limit"
            )
            await self._save(session, "shared_budget_exhausted", {})
            return True
        if call.status == "started":
            # 已准入的动作不能从新的执行栈再次启动。
            raise HarnessError("TOOL_OUTCOME_UNKNOWN", "已开始的动作需要核对原环境")
        if turn.usage.tool_calls >= self.limits(session).max_tool_calls:
            for queued in turn.queue:
                session.history.append(
                    HistoryItem(
                        turn_id=turn.id,
                        kind="tool",
                        call_id=queued.id,
                        action=queued.action,
                        result=ToolResult.failure(
                            "TOOL_NOT_EXECUTED", "工具预算耗尽，动作没有执行"
                        ),
                    )
                )
            turn.queue.clear()
            turn.stop_reason = "tool_call_limit"
            await self._save(session, "tool_budget_exhausted", {})
            return True
        try:
            prepared = self.dispatcher.prepare(session, call.action, self.principal(session))
        except HarnessError as exc:
            await self._output(session, call, ToolResult.failure(exc.code, str(exc)))
            return True
        interaction = next(
            (
                item
                for item in reversed(session.interactions)
                if item.turn_id == turn.id
                and item.call.id == call.id
                and item.call.action == call.action
                and not item.obsolete
                and item.fingerprint == prepared.fingerprint
            ),
            None,
        )
        if prepared.action.name == "ask_user" and prepared.tool is None:
            if interaction is None or interaction.response is None:
                await self._wait(session, call, prepared, question=True)
                return False
            await self._output(
                session, call, ToolResult(ok=True, output={"answer": interaction.answer})
            )
            return True
        granted = any(
            grant.tool == (prepared.tool.config.name if prepared.tool else prepared.action.name)
            and grant.fingerprint == prepared.fingerprint
            for grant in session.grants
        )
        requires = (prepared.tool is not None or prepared.permission == "approval") and (
            session.agent.approvals == "always"
            or session.agent.approvals == "writes"
            and prepared.permission in {"writable", "approval"}
        )
        if requires and not granted:
            if (
                interaction is None
                or interaction.response is None
                or interaction.response == "allow_session"
            ):
                await self._wait(session, call, prepared)
                return False
            if interaction.response == "deny":
                await self._output(
                    session, call, ToolResult.failure("APPROVAL_DENIED", "用户拒绝了这个动作")
                )
                return True
        normalized_arguments = dict(prepared.arguments)
        if prepared.tool and prepared.tool.config.kind == "cli":
            for key in prepared.tool.config.path_args:
                if key in normalized_arguments:
                    normalized_arguments[key] = str(
                        (
                            Path(prepared.tool.config.workdir or ".")
                            / str(normalized_arguments[key])
                        ).resolve()
                    )
        effect_hash = digest(
            {
                "tool": prepared.tool.config.name if prepared.tool else prepared.action.name,
                "arguments": normalized_arguments,
            }
        )
        if prepared.permission == "writable" and any(
            item.turn_id == turn.id and item.kind == "tool" and item.effect_hash == effect_hash
            for item in session.history
        ):
            await self._output(
                session,
                call,
                ToolResult.failure("WRITE_ALREADY_ATTEMPTED", "当前轮次已尝试这个写动作"),
            )
            return True
        call.status = "started"
        call.fingerprint = prepared.fingerprint
        call.effect_hash = effect_hash
        turn.status = TurnStatus.EXECUTING
        turn.usage.tool_calls += 1
        await self._save(
            session,
            "tool_started",
            {"call_id": call.id, "action": call.action.model_dump(mode="json")},
        )
        try:
            timeout = self.limits(session).timeout_seconds - turn.usage.elapsed_seconds
            if prepared.tool:
                timeout = min(timeout, prepared.tool.config.timeout_seconds)
            async with asyncio.timeout(timeout):

                async def progress(message: str, data: dict) -> None:
                    await self.store.append_event(
                        session.id,
                        session.owner,
                        turn.id,
                        "tool_progress",
                        {"call_id": call.id, "message": message, "data": data},
                    )

                async def admit_retry() -> bool:
                    fresh = await self.store.get(session.id, session.owner)
                    active = fresh.turn
                    if (
                        not active
                        or active.id != turn.id
                        or active.status != TurnStatus.EXECUTING
                        or not active.queue
                        or active.queue[0].id != call.id
                        or active.usage.tool_calls >= self.limits(fresh).max_tool_calls
                    ):
                        return False
                    check = self.dispatcher.prepare(fresh, call.action, self.principal(fresh))
                    if check.fingerprint != prepared.fingerprint:
                        return False
                    active.usage.tool_calls += 1
                    active.queue[0].attempts += 1
                    await self._save(
                        fresh,
                        "tool_retry_started",
                        {"call_id": call.id, "attempt": active.queue[0].attempts},
                    )
                    return True

                result = await self.dispatcher.execute(
                    session,
                    prepared,
                    ToolInvocation(session.id, turn.id, call.id, progress, admit_retry),
                )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            result = ToolResult.failure(
                "TOOL_OUTCOME_UNKNOWN" if prepared.permission == "writable" else "TOOL_TIMEOUT",
                "工具执行超时，外部操作需要核对",
            )
        except HarnessError as exc:
            result = ToolResult.failure(exc.code, str(exc))
        except Exception:
            result = ToolResult.failure(
                "TOOL_OUTCOME_UNKNOWN" if prepared.permission == "writable" else "TOOL_ERROR",
                "工具执行异常，外部操作需要核对",
            )
        accepted = await self._output(
            session,
            call,
            result,
            allow_repeated=bool(prepared.tool and prepared.tool.config.allow_repeated_results),
        )
        if not accepted:
            return False
        return not (
            result.ok and isinstance(result.output, dict) and result.output.get("waiting_for_child")
        )

    async def _output(
        self,
        session: SessionRecord,
        call: QueuedCall,
        result: ToolResult,
        *,
        allow_repeated: bool = False,
    ) -> bool:
        assert session.turn is not None
        turn_id = session.turn.id
        try:
            action = self.dispatcher.normalize(call.action)
        except HarnessError:
            action = call.action

        def mutate(current: SessionRecord) -> tuple[str, dict[str, Any]] | None:
            turn = current.turn
            if not turn or not turn.queue or turn.queue[0].id != call.id:
                return None
            queued = turn.queue.pop(0)
            settled = result
            if result.ok and action.kind == "skill":
                if action.name in current.disabled_skills:
                    settled = ToolResult.failure("SKILL_UNAVAILABLE", "用户已经停用这个 Skill")
                elif action.name in session.loaded_skills:
                    current.loaded_skills[action.name] = session.loaded_skills[action.name]
            if result.ok and action.name == "update_plan":
                current.plan = session.plan
            if result.ok and action.name == "save_memory":
                current.memories = session.memories
            if result.ok and action.name == "schedule_task" and isinstance(result.output, dict):
                created = next(
                    (item for item in session.schedules if item.id == result.output.get("id")), None
                )
                if created and not any(item.id == created.id for item in current.schedules):
                    current.schedules.append(created)
            if result.ok and action.name == "cancel_schedule":
                for item in current.schedules:
                    if item.id == action.arguments.get("id"):
                        item.enabled = False
            waiting = (
                settled.ok
                and isinstance(settled.output, dict)
                and settled.output.get("waiting_for_child")
            )
            turn.status = TurnStatus.WAITING_CHILDREN if waiting else TurnStatus.RUNNING
            if waiting:
                current.waiting_child_id = settled.output["waiting_for_child"]
            if not settled.ok:
                turn.usage.errors += 1
            segment = self._segment.get()
            if segment and segment[0] == turn.id:
                turn.usage.elapsed_seconds = max(
                    turn.usage.elapsed_seconds, segment[2] + time.monotonic() - segment[1]
                )
            observed = digest(
                {
                    "action": queued.action.model_dump(mode="json"),
                    "output": settled.output,
                    "error": settled.error.code if settled.error else None,
                }
            )
            turn.no_progress_calls = (
                turn.no_progress_calls + 1
                if not allow_repeated and observed == turn.last_observation_hash
                else 0
            )
            turn.last_observation_hash = observed
            current.history.append(
                HistoryItem(
                    turn_id=turn.id,
                    kind="tool",
                    call_id=queued.id,
                    action=queued.action,
                    result=settled,
                    effect_hash=queued.effect_hash,
                    output_hash=digest(settled.output),
                )
            )
            return "tool_finished", {
                "call_id": queued.id,
                "ok": settled.ok,
                "error": settled.error.model_dump() if settled.error else None,
                "waiting_for_child": current.waiting_child_id if waiting else None,
                "usage": turn.usage.model_dump(mode="json"),
            }

        return await self.store.update(session.id, session.owner, turn_id, mutate) is not None

    async def _wait(
        self,
        session: SessionRecord,
        call: QueuedCall,
        prepared: PreparedCall,
        *,
        question: bool = False,
    ) -> None:
        turn = session.turn
        assert turn is not None
        for previous in session.interactions:
            if (
                previous.turn_id == turn.id
                and previous.call.id == call.id
                and previous.response is None
            ):
                previous.obsolete = True
        item = Interaction(
            turn_id=turn.id,
            session_id=session.id,
            call=call.model_copy(deep=True),
            fingerprint=prepared.fingerprint,
            kind="question" if question else "approval",
            question=prepared.arguments.get("question") if question else None,
            options=prepared.arguments.get("options", []) if question else [],
        )
        session.interactions.append(item)
        turn.status = TurnStatus.WAITING
        await self._save(
            session, "interaction_required", {"interaction": item.model_dump(mode="json")}
        )

    async def respond(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        interaction_id: str,
        request_id: str,
        decision: Literal["allow_once", "allow_session", "deny", "answer"],
        answer: str | None = None,
    ) -> bool:
        payload = digest(
            {
                "turn": turn_id,
                "interaction": interaction_id,
                "decision": decision,
                "answer": answer,
                "actor": owner,
            }
        )
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        turn = session.turn
        if not turn or turn.id != turn_id or turn.status != TurnStatus.WAITING:
            raise HarnessError("STALE_INTERACTION", "这个轮次已经不在等待回复")
        item = next(
            (
                value
                for value in session.interactions
                if value.id == interaction_id and value.turn_id == turn_id
            ),
            None,
        )
        if item is None or item.response is not None or item.obsolete:
            raise HarnessError("STALE_INTERACTION", "交互不存在或已有回复")
        if (
            not turn.queue
            or turn.queue[0].id != item.call.id
            or turn.queue[0].action != item.call.action
        ):
            raise HarnessError("STALE_INTERACTION", "待执行动作已经改变")
        prepared = self.dispatcher.prepare(session, item.call.action, self.principal(session))
        if prepared.fingerprint != item.fingerprint:
            await self._wait(session, turn.queue[0], prepared, question=item.kind == "question")
            raise HarnessError("POLICY_CHANGED", "工具或权限已经改变，需要重新确认")
        if item.kind == "question":
            if decision != "answer" or not answer or not answer.strip() or len(answer) > 4000:
                raise HarnessError("INVALID_RESPONSE", "提问需要提供非空回答")
        elif decision not in {"allow_once", "allow_session", "deny"} or answer is not None:
            raise HarnessError("INVALID_RESPONSE", "审批回复必须是允许一次、允许会话或拒绝")
        item.response, item.answer, item.actor = decision, answer, owner
        if decision == "allow_session":
            session.grants.append(
                ApprovalGrant(
                    tool=prepared.tool.config.name if prepared.tool else prepared.action.name or "",
                    fingerprint=prepared.fingerprint,
                )
            )
        turn.status = TurnStatus.QUEUED
        return await self._save(
            session,
            "interaction_resolved",
            {"interaction_id": item.id, "decision": decision},
            control=(request_id, payload),
        )

    async def cancel(self, session_id: str, owner: str, turn_id: str, request_id: str) -> bool:
        payload = digest({"cancel": turn_id, "actor": owner})
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        turn = session.turn
        if not turn or turn.id != turn_id:
            raise HarnessError("STALE_TURN", "取消请求的轮次已改变")
        if turn.status in TERMINAL_TURNS:
            return await self._save(
                session,
                "cancel_already_terminal",
                {"turn_id": turn_id},
                control=(request_id, payload),
            )
        unknown = interrupt_calls(session)
        turn.status = TurnStatus.CANCELLED
        turn.stop_reason = "cancelled"
        if turn.usage.reservation:
            turn.usage.input_tokens += turn.usage.reservation.input_tokens
            turn.usage.output_tokens += turn.usage.reservation.output_tokens
            turn.usage.estimated_calls += 1
            turn.usage.reservation = None
        return await self._save(
            session, "turn_cancelled", {"unknown_calls": unknown}, control=(request_id, payload)
        )

    async def revoke(self, session_id: str, owner: str, grant_id: str, request_id: str) -> bool:
        payload = digest({"revoke": grant_id, "actor": owner})
        if await self.store.control_seen(session_id, owner, request_id, payload):
            return False
        session = await self.store.get(session_id, owner)
        session.grants = [grant for grant in session.grants if grant.id != grant_id]
        return await self._save(
            session, "grant_revoked", {"grant_id": grant_id}, control=(request_id, payload)
        )

    async def _finish(self, session: SessionRecord, status: TurnStatus, reason: str) -> None:
        turn = session.turn
        assert turn is not None
        if turn.status in TERMINAL_TURNS:
            return
        if turn.usage.reservation:
            turn.usage.input_tokens += turn.usage.reservation.input_tokens
            turn.usage.output_tokens += turn.usage.reservation.output_tokens
            turn.usage.estimated_calls += 1
            turn.usage.reservation = None
        interrupt_calls(session)
        turn.status = status
        turn.stop_reason = reason
        await self._save(session, "turn_completed", {"status": status.value, "reason": reason})

    async def interrupt(
        self,
        session_id: str,
        owner: str,
        turn_id: str,
        reason: str,
        elapsed_seconds: float,
    ) -> None:
        session = await self.store.get(session_id, owner)
        if session.turn and session.turn.id == turn_id:
            session.turn.usage.elapsed_seconds = max(
                session.turn.usage.elapsed_seconds, elapsed_seconds
            )
            await self._finish(session, TurnStatus.FAILED, reason)
