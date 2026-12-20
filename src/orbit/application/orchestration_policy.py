"""任务级故障策略。

会话运行时只看到某一个 turn 的 usage；一个任务被员工结果反复唤醒后，每个新
turn 都会重置这类计数。编排器需要一个跨 turn 的同类失败预算，避免模型以
“再试一次”的方式无限消耗同一任务的时间。
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from orbit.domain.harness import HistoryItem
from orbit.domain.orchestration import TaskBudgetState


@dataclass(frozen=True)
class FailureBudgetDecision:
    stop: bool = False
    code: str | None = None
    count: int = 0
    reason: str | None = None


def _failure_codes(
    history: Iterable[HistoryItem], window_started_at: str | None = None
) -> Counter[str]:
    """只统计大写的模型/基础设施错误码，不把普通提示当成失败预算。"""
    codes: Counter[str] = Counter()
    for item in history:
        if window_started_at is not None and item.ts < window_started_at:
            continue
        text = (item.text or "").strip()
        if item.kind == "notice" and text and text.isupper() and "_" in text:
            codes[text] += 1
    return codes


class TaskFailurePolicy:
    def __init__(self, *, max_same_failure: int = 3) -> None:
        self.max_same_failure = max_same_failure

    def observe(
        self, state: TaskBudgetState, history: Iterable[HistoryItem]
    ) -> FailureBudgetDecision:
        """刷新持久化的失败计数，并按同类失败次数给出熔断决定。"""
        counts = _failure_codes(history, state.failure_window_started_at)
        state.failure_counts = dict(counts)
        if not counts:
            return FailureBudgetDecision()
        code, count = counts.most_common(1)[0]
        if count >= self.max_same_failure:
            return FailureBudgetDecision(
                stop=True,
                code=code,
                count=count,
                reason=(
                    f"同类模型失败 {code} 已出现 {count} 次，超过任务级失败预算 "
                    f"{self.max_same_failure}，已停止自动重试"
                ),
            )
        return FailureBudgetDecision(code=code, count=count)
