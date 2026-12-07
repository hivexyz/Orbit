"""所有退出路径共享收尾契约，部分成果与任务成功状态分别表达。"""

from orbit.agent.budget import BudgetManager
from orbit.agent.memory import ContextManager
from orbit.domain.models import Error, TaskReport, ToolResult
from orbit.domain.reports import bound_report


class Finalizer:
    def finish(
        self,
        memory: ContextManager,
        budget: BudgetManager,
        result: ToolResult,
        *,
        reason: str = "completed",
        answer: str | None = None,
    ) -> ToolResult:
        if result.error:
            if result.error.code in {
                "STEP_LIMIT",
                "TURN_LIMIT",
                "TOKEN_LIMIT",
                "MODEL_CALL_LIMIT",
                "RECOVERY_LIMIT",
                "MODEL_CONTEXT_LIMIT",
            }:
                reason = "budget_exhausted"
            elif result.error.code == "TASK_TIMEOUT":
                reason = "timeout"
        completed = result.ok and reason == "completed" and not memory.issues
        if result.ok and memory.issues:
            result = ToolResult.failure("INCOMPLETE_TASK", "仍有未解决的执行问题")
            reason = "incomplete"
        text = answer
        if not text:
            if completed:
                text = "任务已完成，结果与证据已记录。"
            else:
                text = f"任务未完成；已记录 {memory.completed_total} 个完成步骤，证据可从归档读取。"
        unfinished = memory.open_issues()
        if result.error and result.error.message not in unfinished:
            unfinished.append(result.error.message)
        result.report = TaskReport(
            completed=completed,
            termination_reason=reason,
            answer=text,
            completed_steps=list(memory.completed),
            evidence=list(memory.evidence),
            completed_steps_total=memory.completed_total,
            unfinished=unfinished,
            usage=budget.snapshot(),
            activated_skills=list(memory.active_skills),
        )
        bound_report(result.report, memory.config.max_report_bytes)
        if not completed and result.output is None:
            result.output = {
                "partial": True,
                "completed_steps": [item.model_dump() for item in memory.completed],
                "evidence_ids": [item.evidence_id for item in memory.evidence],
            }
        return result

    def failure(
        self, memory: ContextManager, budget: BudgetManager, error: Error, *, reason: str = "failed"
    ) -> ToolResult:
        return self.finish(memory, budget, ToolResult(ok=False, error=error), reason=reason)
