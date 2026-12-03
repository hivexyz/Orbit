import pytest

from orbit.agent.budget import BudgetExceeded, BudgetManager
from orbit.config.models import BudgetConfig, RuntimeConfig
from orbit.domain.models import ModelUsage


def test_budget_counts_turns_model_calls_tools_and_recovery_separately():
    budget = BudgetManager(BudgetConfig(max_turns=1, max_model_calls=2, max_tool_calls=3))
    budget.consume_turn()
    for _ in range(3):
        budget.consume_tool()
    budget.reserve_model(100, 50)
    budget.settle_model(ModelUsage(input_tokens=80, output_tokens=20))
    budget.consume_recovery()
    usage = budget.snapshot()
    assert (usage.turns, usage.tool_calls, usage.model_calls, usage.recovery_attempts) == (
        1,
        3,
        1,
        1,
    )
    assert (usage.input_tokens, usage.output_tokens, usage.estimated_calls) == (80, 20, 0)
    with pytest.raises(BudgetExceeded, match="工具调用"):
        budget.consume_tool()
    with pytest.raises(BudgetExceeded, match="轮次"):
        budget.consume_turn()


def test_budget_reserves_and_conservatively_accounts_failed_calls():
    budget = BudgetManager(BudgetConfig(max_total_tokens=2048))
    budget.reserve_model(800, 1000)
    assert budget.snapshot().input_tokens == 800
    assert budget.snapshot().estimated_calls == 1
    budget.settle_model()
    assert budget.snapshot().remaining_tokens == 248
    with pytest.raises(BudgetExceeded, match="token"):
        budget.reserve_model(200, 100)
    assert budget.snapshot().model_calls == 1


def test_budget_model_and_recovery_limits_do_not_depend_on_turns():
    budget = BudgetManager(BudgetConfig(max_model_calls=1, max_recovery_attempts=0))
    budget.reserve_model(10, 20)
    budget.settle_model()
    with pytest.raises(BudgetExceeded) as exhausted:
        budget.reserve_model(10, 20)
    assert exhausted.value.code == "MODEL_CALL_LIMIT"
    with pytest.raises(BudgetExceeded) as exhausted:
        budget.consume_recovery()
    assert exhausted.value.code == "RECOVERY_LIMIT"


def test_budget_uses_monotonic_deadline():
    clock = [100.0]
    budget = BudgetManager(BudgetConfig(), timeout_seconds=5, clock=lambda: clock[0])
    clock[0] = 105.0
    with pytest.raises(BudgetExceeded) as exhausted:
        budget.consume_tool()
    assert exhausted.value.code == "TASK_TIMEOUT"
    assert budget.snapshot().remaining_seconds == 0


def test_legacy_max_steps_is_still_supported():
    legacy = RuntimeConfig(max_steps=3).effective_budget()
    assert (legacy.max_turns, legacy.max_model_calls, legacy.max_tool_calls) == (3, 4, 3)
    custom = RuntimeConfig(max_steps=3, budget=BudgetConfig(max_tool_calls=20)).effective_budget()
    assert custom.max_tool_calls == 20
