"""编排层契约：结构化结果与有预算的工作上下文。"""

from orbit.application.orchestration_policy import TaskFailurePolicy
from orbit.application.team_context import TeamContextBuilder
from orbit.domain.harness import HistoryItem
from orbit.domain.orchestration import (
    ResultArtifact,
    TaskBudgetState,
    external_resume_eligibility,
)
from orbit.domain.team import TeamJob


def _job(
    task_id: str,
    *,
    status: str = "completed",
    text: str = "任务",
    output: str | None = "已完成",
    error: str | None = None,
    kind: str = "conversation",
) -> TeamJob:
    return TeamJob(
        id=task_id,
        owner="local",
        agent_id="agent",
        agent_revision=1,
        request_id=task_id,
        text=text,
        kind=kind,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        output=output,
        error=error,
    )


def test_result_artifact_separates_partial_and_stale_output():
    completed = ResultArtifact.from_execution("completed", " 完整结果 ", None)
    assert completed.status == "completed"
    assert completed.summary == "完整结果"
    partial = ResultArtifact.from_execution("failed", "一版旧草稿", "任务已超过期限")
    assert partial.status == "partial"
    assert partial.summary == "一版旧草稿"
    assert partial.unresolved == ["任务已超过期限"]
    failed = ResultArtifact.from_execution("failed", "", "boom")
    assert failed.status == "failed" and failed.unresolved == ["boom"]
    combined = ResultArtifact.aggregate(
        [completed, ResultArtifact.from_execution("completed", "另一个结果")]
    )
    assert combined.status == "completed"
    assert "完整结果" in combined.summary and "另一个结果" in combined.summary
    assert ResultArtifact.aggregate([completed, failed]).status == "partial"


def test_context_builder_only_uses_bounded_terminal_conversations():
    builder = TeamContextBuilder(
        keep_recent=3, max_result_chars=12, max_request_chars=8, max_total_tokens=5000
    )
    jobs = [  # newest first, same shape as TeamStore.jobs
        _job("new", text="新的提问", output="A" * 100),
        _job(
            "failed",
            status="failed",
            text="失败的提问",
            output="很旧的草稿，不应该进入上下文",
            error="任务已超过期限",
        ),
        _job("employee", text="内部员工任务", output="内部输出", kind="employee"),
        _job("running", status="running", text="进行中", output=None),
        _job("old", text="旧问题", output="旧答案"),
        _job("older", text="更旧问题", output="更旧答案"),
    ]
    entries = builder.build(jobs)
    assert [entry["task_id"] for entry in entries] == ["old", "failed", "new"]
    assert entries[0]["result"] == "旧答案"
    assert entries[1]["status"] == "failed"
    assert entries[1]["result"].startswith("未完成：")
    assert "旧草稿" not in entries[1]["result"]
    assert entries[2]["result"].endswith("…")


def test_context_builder_drops_oldest_when_budget_is_exhausted():
    builder = TeamContextBuilder(
        keep_recent=5, max_result_chars=100, max_request_chars=100, max_total_tokens=500
    )
    jobs = [
        _job("new", text="新任务", output="新" * 100),
        _job("old", text="旧任务", output="旧" * 100),
    ]
    entries = builder.build(jobs)
    assert [entry["task_id"] for entry in entries] == ["new"]


def test_task_failure_policy_accumulates_across_turns_and_trips():
    policy = TaskFailurePolicy(max_same_failure=3)
    state = TaskBudgetState()
    first = policy.observe(
        state,
        [HistoryItem(turn_id="t1", kind="notice", text="MODEL_RESPONSE_LIMIT")],
    )
    assert not first.stop and state.failure_counts == {"MODEL_RESPONSE_LIMIT": 1}
    # 新 turn 再出现同类错误时，会话自己的 usage 会重置，但任务级预算不应重置。
    second = policy.observe(
        state,
        [
            HistoryItem(turn_id="t1", kind="notice", text="MODEL_RESPONSE_LIMIT"),
            HistoryItem(turn_id="t2", kind="notice", text="MODEL_RESPONSE_LIMIT"),
        ],
    )
    assert not second.stop and state.failure_counts == {"MODEL_RESPONSE_LIMIT": 2}
    trip = policy.observe(
        state,
        [
            HistoryItem(turn_id="t1", kind="notice", text="MODEL_RESPONSE_LIMIT"),
            HistoryItem(turn_id="t2", kind="notice", text="MODEL_RESPONSE_LIMIT"),
            HistoryItem(turn_id="t3", kind="notice", text="MODEL_RESPONSE_LIMIT"),
        ],
    )
    assert trip.stop and trip.code == "MODEL_RESPONSE_LIMIT" and trip.count == 3
    assert state.failure_counts == {"MODEL_RESPONSE_LIMIT": 3}


def test_task_failure_policy_starts_a_new_window_after_child_progress():
    policy = TaskFailurePolicy(max_same_failure=3)
    state = TaskBudgetState(failure_window_started_at="2026-01-02T00:00:00+00:00")
    history = [
        HistoryItem(
            turn_id="t1",
            kind="notice",
            text="MODEL_RESPONSE_LIMIT",
            ts="2026-01-01T00:00:00+00:00",
        ),
        HistoryItem(
            turn_id="t1",
            kind="notice",
            text="MODEL_RESPONSE_LIMIT",
            ts="2026-01-01T00:00:01+00:00",
        ),
        HistoryItem(
            turn_id="t2",
            kind="notice",
            text="MODEL_TRANSPORT_ERROR",
            ts="2026-01-02T00:00:01+00:00",
        ),
    ]
    decision = policy.observe(state, history)
    assert not decision.stop
    assert state.failure_counts == {"MODEL_TRANSPORT_ERROR": 1}


def test_external_resume_eligibility_is_one_domain_policy():
    ok = external_resume_eligibility(
        executor="external", status="failed", engine_session_id="sess", parent_id=None
    )
    assert ok.available and ok.code is None
    not_external = external_resume_eligibility(
        executor="orbit", status="failed", engine_session_id="sess", parent_id=None
    )
    assert not not_external.available and not_external.code == "TASK_NOT_EXTERNAL"
    child = external_resume_eligibility(
        executor="external", status="failed", engine_session_id="sess", parent_id="parent"
    )
    assert child.code == "TASK_SCOPE"
    completed = external_resume_eligibility(
        executor="external", status="completed", engine_session_id="sess", parent_id=None
    )
    assert completed.code == "TASK_NOT_FAILED"
    missing = external_resume_eligibility(
        executor="external", status="failed", engine_session_id=None, parent_id=None
    )
    assert missing.code == "SESSION_MISSING"
