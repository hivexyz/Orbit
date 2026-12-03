from orbit.agent.budget import BudgetManager
from orbit.agent.finalizer import Finalizer
from orbit.agent.memory import ContextManager
from orbit.config.models import BudgetConfig, MemoryConfig
from orbit.domain.models import Action, Error, ToolResult


def test_finalizer_preserves_partial_steps_and_budget_reason():
    memory = ContextManager()
    evidence = memory.archive("query", {}, {"value": 42}, call_id="query-call", step=1)
    memory.observe(
        Action(kind="tool", name="query"),
        ToolResult(ok=True, output={"value": 42}, evidence_id=evidence.evidence_id),
    )
    result = Finalizer().failure(
        memory, BudgetManager(BudgetConfig()), Error(code="STEP_LIMIT", message="工具预算耗尽")
    )
    assert not result.ok
    assert result.report.termination_reason == "budget_exhausted"
    assert result.report.completed_steps_total == 1
    assert result.output["evidence_ids"] == [evidence.evidence_id]


def test_finalizer_cannot_hide_unresolved_error_with_final_answer():
    memory = ContextManager()
    memory.observe(
        Action(kind="tool", name="query"), ToolResult.failure("INVALID_DATA", "数据缺失")
    )
    result = Finalizer().finish(
        memory, BudgetManager(BudgetConfig()), ToolResult(ok=True), answer="任务已完成"
    )
    assert not result.report.completed
    assert result.error.code == "INCOMPLETE_TASK"
    assert result.report.unfinished


def test_report_trimming_preserves_archived_evidence_and_total_count():
    memory = ContextManager(MemoryConfig(max_report_bytes=2048))
    for index in range(12):
        evidence = memory.archive(
            "query", {}, {"text": "x" * 2000}, call_id=str(index), step=index + 1
        )
        memory.observe(
            Action(kind="tool", name="query"), ToolResult(ok=True, evidence_id=evidence.evidence_id)
        )
    result = Finalizer().finish(memory, BudgetManager(BudgetConfig()), ToolResult(ok=True))
    assert len(result.report.model_dump_json().encode()) <= 2048
    assert result.report.completed_steps_total == 12
    assert len(memory.evidence) == 12
