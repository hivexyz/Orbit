import pytest

from orbit.agent.recovery import ProgressTracker, RecoveryKind, RecoveryPolicy, fingerprint
from orbit.config.models import ToolConfig
from orbit.domain.models import Error, ToolResult
from tests.support.tools import StubTool


@pytest.mark.parametrize(
    "error,kind",
    [
        (Error(code="INVALID_ARGUMENTS", message="参数"), RecoveryKind.REPAIR),
        (Error(code="MCP_TRANSPORT_ERROR", message="临时", retryable=True), RecoveryKind.RETRY),
        (Error(code="OUTPUT_LIMIT", message="过大"), RecoveryKind.REPLAN),
        (Error(code="PERMISSION_DENIED", message="权限"), RecoveryKind.STOP),
        (Error(code="INVALID_DATA", message="业务"), RecoveryKind.STOP),
    ],
)
def test_recovery_direction_uses_stable_error_code(error, kind):
    assert RecoveryPolicy().decide(error).kind == kind
    assert RecoveryPolicy().decide(error, writable=True).kind == RecoveryKind.STOP


def test_progress_tracks_repeated_results_and_explicit_polling():
    progress = ProgressTracker(max_no_progress=2)
    result = ToolResult(ok=True, output={"status": "waiting"})
    assert progress.observe("query", {}, result)
    assert not progress.observe("query", {}, result)
    assert not progress.observe("query", {}, result)
    assert progress.stalled
    assert progress.observe("query", {}, result, allow_repeated=True)
    assert not progress.stalled
    assert fingerprint("query", {"a": 1, "b": 2}) == fingerprint("query", {"b": 2, "a": 1})


async def test_cache_hit_is_audited_without_another_tool_call(make_context):
    tool = StubTool(
        ToolConfig(
            name="sample", kind="builtin", description="查询", idempotent=True, cache_ttl_seconds=60
        )
    )
    context = make_context(tool)
    first = await context.call_tool("sample", {})
    second = await context.call_tool("sample", {})
    assert second.cached
    assert second.evidence_id == first.evidence_id
    assert len(tool.calls) == 1
    assert context.budget.snapshot().tool_calls == 1
    assert context.trace.events[-1]["event_type"] == "tool_cache_hit"


@pytest.mark.parametrize("permission,idempotent", [("writable", True), ("readonly", False)])
def test_cache_requires_readonly_and_idempotent_contract(permission, idempotent):
    with pytest.raises(ValueError, match="缓存"):
        ToolConfig(
            name="sample",
            kind="builtin",
            description="工具",
            permission=permission,
            idempotent=idempotent,
            cache_ttl_seconds=1,
        )
