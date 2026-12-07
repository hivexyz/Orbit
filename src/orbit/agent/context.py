"""一个任务共享一个上下文；所有工具调用必须经过此处的统一执行入口。"""

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from orbit.agent.budget import BudgetExceeded, BudgetManager
from orbit.agent.memory import ContextManager
from orbit.agent.recovery import ProgressTracker, fingerprint
from orbit.config.models import BudgetConfig, MemoryConfig, RecoveryConfig
from orbit.domain.models import Principal, ToolResult
from orbit.domain.ports import EvidenceSink, TraceSink
from orbit.security.exceptions import AccessDenied
from orbit.security.policy import authorize
from orbit.security.redaction import Redactor
from orbit.tools.base import ToolRegistry


@dataclass
class ExecutionContext:
    task_id: str
    principal: Principal
    registry: ToolRegistry
    trace: TraceSink
    redactor: Redactor
    max_steps: int
    step: int = 0
    skill_name: str | None = None
    workflow_name: str | None = None
    skill_evidence_ids: list[str] | None = None
    budget_config: BudgetConfig | None = None
    memory_config: MemoryConfig | None = None
    recovery_config: RecoveryConfig | None = None
    timeout_seconds: float = 120
    evidence_sink: EvidenceSink | None = None
    budget: BudgetManager = field(init=False)
    memory: ContextManager = field(init=False)
    progress: ProgressTracker = field(init=False)
    _cache: dict[str, tuple[float, ToolResult]] = field(default_factory=dict, init=False)
    _write_attempts: set[str] = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        settings = self.budget_config or BudgetConfig(
            max_turns=self.max_steps,
            max_model_calls=self.max_steps + 1,
            max_tool_calls=self.max_steps,
        )
        self.budget = BudgetManager(settings, self.timeout_seconds)
        self.memory = ContextManager(self.memory_config)
        self.progress = ProgressTracker(
            (self.recovery_config or RecoveryConfig()).max_no_progress_turns
        )

    async def emit(self, event: str, payload: dict[str, Any], **fields: Any) -> None:
        await self.trace.append_event(
            self.task_id,
            event,
            self.redactor.redact(payload),
            step=self.step,
            skill=self.skill_name,
            workflow=self.workflow_name,
            **fields,
        )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        async def reject(code: str, message: str) -> ToolResult:
            result = ToolResult.failure(code, message)
            await self.emit("tool_rejected", result.model_dump(mode="json"), tool=name)
            return result

        try:
            tool = self.registry.get(name)
        except KeyError:
            return await reject("UNKNOWN_TOOL", "工具未注册")
        try:
            authorize(self.principal, tool.config)
        except AccessDenied as exc:
            return await reject("PERMISSION_DENIED", str(exc))
        errors = tool.validate(arguments)
        if errors:
            return await reject("INVALID_ARGUMENTS", "; ".join(errors))

        try:
            self.budget.check_time()
        except BudgetExceeded as exc:
            return await reject(exc.code, str(exc))

        cache_key = fingerprint(name, arguments)
        if tool.config.permission == "writable" and cache_key in self._write_attempts:
            return await reject(
                "WRITE_ALREADY_ATTEMPTED", "当前任务已尝试这个写动作，请核对副作用后另建任务"
            )
        cached = self._cache.get(cache_key)
        if cached and cached[0] > time.monotonic():
            result = cached[1].model_copy(deep=True, update={"cached": True, "elapsed_ms": 0})
            await self.emit("tool_cache_hit", {"evidence_id": result.evidence_id}, tool=name)
            if self.skill_evidence_ids is not None and result.evidence_id:
                self.skill_evidence_ids.append(result.evidence_id)
            return result

        result = ToolResult.failure("TOOL_INTERNAL_ERROR", "工具执行失败")
        for attempt in range(1, tool.config.retry.max_attempts + 1):
            try:
                self.budget.consume_tool()
            except BudgetExceeded as exc:
                return await reject(exc.code, str(exc))
            self.step = self.budget.usage.tool_calls
            if tool.config.permission == "writable":
                self._write_attempts.add(cache_key)
            call_id = uuid4().hex
            await self.emit(
                "tool_call",
                {"arguments": arguments, "attempt": attempt},
                tool=name,
                call_id=call_id,
            )
            start = time.monotonic()
            try:
                async with asyncio.timeout(
                    min(tool.config.timeout_seconds, self.budget.remaining_seconds())
                ):
                    result = await tool.execute(arguments)
            except TimeoutError:
                result = ToolResult.failure("TOOL_TIMEOUT", "工具执行超时", retryable=True)
            except asyncio.CancelledError:
                await self.emit("tool_cancelled", {}, tool=name, call_id=call_id)
                raise
            except Exception:
                result = ToolResult.failure("TOOL_INTERNAL_ERROR", "工具执行发生内部错误")
            if result.error and tool.config.permission == "writable":
                # 写操作失败可能已产生副作用，不能把它标为可安全重试。
                result.error.retryable = False
            result.elapsed_ms = int((time.monotonic() - start) * 1000)
            # 扩展工具同样受到输出契约约束，避免绕过统一层的结果大小限制。
            try:
                size = len(json.dumps(result.output, ensure_ascii=False, allow_nan=False).encode())
            except (ValueError, TypeError, RecursionError):
                result = ToolResult.failure("INVALID_OUTPUT", "工具结果不是合法 JSON 数据")
                size = 0
            if size > tool.config.output_max_bytes:
                result = ToolResult.failure("OUTPUT_LIMIT", "工具输出超过配置上限")
            result = ToolResult.model_validate(self.redactor.redact(result.model_dump()))
            if result.ok:
                evidence = self.memory.archive(
                    name,
                    self.redactor.redact(arguments),
                    result.output,
                    call_id=call_id,
                    step=self.step,
                )
                result.evidence_id = evidence.evidence_id
                result.evidence_ids = [evidence.evidence_id]
                if self.skill_evidence_ids is not None:
                    self.skill_evidence_ids.append(evidence.evidence_id)
                if self.evidence_sink:
                    await self.evidence_sink.put_evidence(self.task_id, evidence, result.output)
                self.memory.complete("tool", name, [evidence.evidence_id])
            await self.emit(
                "tool_result", result.model_dump(mode="json"), tool=name, call_id=call_id
            )
            if result.ok or not result.error or not result.error.retryable:
                break
            if attempt < tool.config.retry.max_attempts:
                try:
                    self.budget.consume_recovery()
                except BudgetExceeded as exc:
                    return await reject(exc.code, str(exc))
                delay = tool.config.retry.initial_delay_seconds * 2 ** (attempt - 1)
                await self.emit(
                    "tool_retry", {"attempt": attempt, "delay_seconds": delay}, tool=name
                )
                await asyncio.sleep(delay + random.uniform(0, delay / 4))
        if result.ok and tool.config.cache_ttl_seconds:
            self._cache[cache_key] = (
                time.monotonic() + tool.config.cache_ttl_seconds,
                result.model_copy(deep=True),
            )
        return result

    async def read_evidence(
        self, evidence_id: str, *, offset: int = 0, limit: int = 2048
    ) -> ToolResult:
        if offset < 0 or not 1 <= limit <= 4096:
            return ToolResult.failure("INVALID_ARGUMENTS", "证据分页参数不合法")
        try:
            self.budget.consume_tool()
        except BudgetExceeded as exc:
            return ToolResult.failure(exc.code, str(exc))
        self.step = self.budget.usage.tool_calls
        stored = (
            await self.evidence_sink.get_evidence(self.task_id, evidence_id)
            if self.evidence_sink
            else self.memory.local_evidence(evidence_id)
        )
        if stored is None:
            return ToolResult.failure("EVIDENCE_NOT_FOUND", "当前任务没有这条归档证据")
        evidence, output = stored
        text = json.dumps(output, ensure_ascii=False, allow_nan=False)
        result = ToolResult(
            ok=True,
            evidence_id=evidence.evidence_id,
            output={
                "evidence_id": evidence_id,
                "content": text[offset : offset + limit],
                "total_chars": len(text),
                "next_offset": offset + limit if offset + limit < len(text) else None,
            },
        )
        await self.emit(
            "evidence_read", {"evidence_id": evidence_id, "offset": offset, "limit": limit}
        )
        return result
