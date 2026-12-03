"""分开计量决策、请求、工具与恢复成本；失败请求也不能无限重试。"""

import time
from collections.abc import Callable

from orbit.config.models import BudgetConfig
from orbit.domain.models import BudgetUsage, ModelUsage


class BudgetExceeded(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class BudgetManager:
    def __init__(
        self,
        config: BudgetConfig,
        timeout_seconds: float = 120,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.clock = clock
        self.started_at = clock()
        self.deadline = self.started_at + timeout_seconds
        self.usage = BudgetUsage()
        self._reservation: ModelUsage | None = None

    def check_time(self) -> None:
        if self.clock() >= self.deadline:
            raise BudgetExceeded("TASK_TIMEOUT", "任务总执行时间超过上限")

    def remaining_seconds(self) -> float:
        return max(0, self.deadline - self.clock())

    def consume_turn(self) -> None:
        self.check_time()
        if self.usage.turns >= self.config.max_turns:
            raise BudgetExceeded("TURN_LIMIT", "Agent 执行轮次预算耗尽")
        self.usage.turns += 1

    def reserve_model(self, input_tokens: int, output_tokens: int) -> None:
        if input_tokens < 0 or output_tokens < 0:
            raise ValueError("token 预留不能为负数")
        self.check_time()
        if self._reservation is not None:
            raise RuntimeError("前一次模型请求尚未结算")
        if self.usage.model_calls >= self.config.max_model_calls:
            raise BudgetExceeded("MODEL_CALL_LIMIT", "模型请求次数预算耗尽")
        total = self.usage.input_tokens + self.usage.output_tokens + input_tokens + output_tokens
        if total > self.config.max_total_tokens:
            raise BudgetExceeded("TOKEN_LIMIT", "累计 token 预算不足以发起下一次请求")
        self._reservation = ModelUsage(
            input_tokens=input_tokens, output_tokens=output_tokens, estimated=True
        )
        self.usage.model_calls += 1

    def settle_model(self, actual: ModelUsage | None = None) -> None:
        reservation = self._reservation
        if reservation is None:
            raise RuntimeError("模型请求没有对应的预算预留")
        charged = actual or reservation
        self._reservation = None
        self.usage.input_tokens += charged.input_tokens
        self.usage.output_tokens += charged.output_tokens
        self.usage.estimated_calls += int(charged.estimated)
        if self.usage.input_tokens + self.usage.output_tokens > self.config.max_total_tokens:
            raise BudgetExceeded("TOKEN_LIMIT", "模型返回的实际用量超过累计 token 预算")

    def consume_tool(self) -> None:
        self.check_time()
        if self.usage.tool_calls >= self.config.max_tool_calls:
            # 保留原错误码，已有调用方可以继续识别工具次数超限。
            raise BudgetExceeded("STEP_LIMIT", "工具调用次数预算耗尽")
        self.usage.tool_calls += 1

    def consume_recovery(self) -> None:
        self.check_time()
        if self.usage.recovery_attempts >= self.config.max_recovery_attempts:
            raise BudgetExceeded("RECOVERY_LIMIT", "错误恢复预算耗尽")
        self.usage.recovery_attempts += 1

    def snapshot(self) -> BudgetUsage:
        snapshot = self.usage.model_copy(deep=True)
        if self._reservation:
            # 取消时尚未收到用量的请求按预留值记为估算，避免漏报在途成本。
            snapshot.input_tokens += self._reservation.input_tokens
            snapshot.output_tokens += self._reservation.output_tokens
            snapshot.estimated_calls += 1
            snapshot.usage_complete = False
        return snapshot.model_copy(
            update={
                "elapsed_seconds": round(self.clock() - self.started_at, 3),
                "remaining_seconds": round(self.remaining_seconds(), 3),
                "remaining_turns": max(0, self.config.max_turns - snapshot.turns),
                "remaining_model_calls": max(0, self.config.max_model_calls - snapshot.model_calls),
                "remaining_tool_calls": max(0, self.config.max_tool_calls - snapshot.tool_calls),
                "remaining_recovery_attempts": max(
                    0, self.config.max_recovery_attempts - snapshot.recovery_attempts
                ),
                "remaining_tokens": max(
                    0, self.config.max_total_tokens - snapshot.input_tokens - snapshot.output_tokens
                ),
            }
        )
