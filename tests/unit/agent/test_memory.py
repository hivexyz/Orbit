import pytest

from orbit.agent.memory import ContextManager
from orbit.config.models import MemoryConfig
from orbit.domain.models import Action, ToolResult
from orbit.domain.tokens import estimate_tokens


def test_context_manager_keeps_full_local_evidence_and_bounded_preview():
    memory = ContextManager(MemoryConfig(keep_recent=2, observation_chars=128))
    original = {"text": "x" * 2000, "source": "https://example.com/report"}
    evidence = memory.archive("query", {}, original, call_id="call", step=1)
    assert len(evidence.excerpt) == 128
    assert evidence.sources == ["https://example.com/report"]
    assert memory.local_evidence(evidence.evidence_id)[1] == original
    assert original["text"] == "x" * 2000


def test_context_window_trimming_does_not_mutate_working_records():
    memory = ContextManager(MemoryConfig(max_context_tokens=1200, observation_chars=128))
    for index in range(10):
        memory.observe(
            Action(kind="tool", name=f"query_{index}"), ToolResult(ok=True, output={"value": index})
        )
    rendered = memory.render({"remaining_turns": 1})
    assert estimate_tokens(rendered[0]) <= 1200
    assert memory.completed_total == 10
    assert len(memory.recent) == 5


def test_only_successful_recoverable_alternatives_resolve_issues():
    memory = ContextManager()
    memory.observe(
        Action(kind="tool", name="first"),
        ToolResult.failure("MCP_TRANSPORT_ERROR", "故障", retryable=True),
    )
    memory.observe(
        Action(kind="tool", name="private"), ToolResult.failure("PERMISSION_DENIED", "拒绝")
    )
    memory.resolve_issues(["tool:first"], ToolResult.failure("INVALID_DATA", "失败"))
    assert "tool:first" in memory.issues
    memory.resolve_issues(["tool:first", "tool:private"], ToolResult(ok=True, output={"value": 1}))
    assert "tool:first" not in memory.issues
    assert "tool:private" in memory.issues


def test_retention_evicts_only_local_payload_and_preserves_index():
    memory = ContextManager(MemoryConfig(keep_recent=1))
    first = memory.archive("query", {}, {"value": 1}, call_id="first", step=1)
    memory.archive("query", {}, {"value": 2}, call_id="second", step=2)
    assert memory.local_evidence(first.evidence_id) is None
    assert memory.evidence[0].evidence_id == first.evidence_id


@pytest.mark.parametrize("code", ["PERMISSION_DENIED", "INVALID_DATA"])
def test_error_code_is_not_inferred_from_message_text(code):
    memory = ContextManager()
    memory.observe(
        Action(kind="tool", name="query"),
        ToolResult.failure(code, "message mentions INVALID_ARGUMENTS"),
    )
    memory.resolve_transient_issues()
    assert memory.issues["tool:query"].code == code
