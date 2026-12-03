import asyncio

import pytest

from orbit.config.models import ToolConfig
from orbit.domain.models import Principal, ToolResult
from tests.support.tools import StubTool


async def test_context_retries_only_retryable_idempotent_tools(make_context):
    tool = StubTool(
        config=ToolConfig(
            name="sample",
            kind="builtin",
            description="测试",
            idempotent=True,
            retry={"max_attempts": 3, "initial_delay_seconds": 0.01},
        ),
        results=[
            ToolResult.failure("UNAVAILABLE", "暂时不可用", retryable=True),
            ToolResult(ok=True, output={"value": 1}),
        ],
    )
    context = make_context(tool)
    result = await context.call_tool("sample", {})
    assert result.ok
    assert len(tool.calls) == 2
    events = context.trace.events
    calls = [e for e in events if e["event_type"] == "tool_call"]
    returns = [e for e in events if e["event_type"] == "tool_result"]
    assert [c["call_id"] for c in calls] == [r["call_id"] for r in returns]
    assert calls[0]["call_id"] != calls[1]["call_id"]
    assert [c["payload"]["attempt"] for c in calls] == [1, 2]


async def test_context_does_not_retry_business_errors(make_context):
    tool = StubTool(results=[ToolResult.failure("INVALID_DATA", "数据错误")])
    result = await make_context(tool).call_tool("sample", {})
    assert result.error.code == "INVALID_DATA"
    assert len(tool.calls) == 1


@pytest.mark.parametrize(
    "arguments,principal,error",
    [
        ({"unexpected": True}, Principal(name="caller"), "INVALID_ARGUMENTS"),
        ({}, Principal(name="caller", allowed_tools=[]), "PERMISSION_DENIED"),
    ],
)
async def test_context_rejects_invalid_or_forbidden_calls(
    make_context, arguments, principal, error
):
    tool = StubTool()
    result = await make_context(tool, principal).call_tool("sample", arguments)
    assert result.error.code == error
    assert tool.calls == []


async def test_context_bounds_steps_and_outputs(make_context):
    tool = StubTool(results=[ToolResult(ok=True, output={"text": "x" * 70000})])
    context = make_context(tool, max_steps=1)
    assert (await context.call_tool("sample", {})).error.code == "OUTPUT_LIMIT"
    assert (await context.call_tool("sample", {})).error.code == "STEP_LIMIT"
    assert len(tool.calls) == 1
    assert (await context.call_tool("missing", {})).error.code == "UNKNOWN_TOOL"


async def test_context_enforces_backend_timeout(make_context):
    tool = StubTool(
        config=ToolConfig(name="sample", kind="builtin", description="测试", timeout_seconds=0.02),
        delay=30,
    )
    result = await make_context(tool).call_tool("sample", {})
    assert result.error.code == "TOOL_TIMEOUT"
    assert tool.cancelled.is_set()


async def test_context_redacts_result_before_use_and_trace(make_context):
    tool = StubTool(
        results=[ToolResult(ok=True, output={"text": "sensitive-literal", "token": "value"})]
    )
    context = make_context(tool, secrets=["sensitive-literal"])
    result = await context.call_tool("sample", {})
    assert result.output == {"text": "***", "token": "***"}
    assert context.trace.events[-1]["payload"]["output"] == result.output


async def test_context_cancellation_is_propagated(make_context):
    tool = StubTool(delay=30)
    execution = asyncio.create_task(make_context(tool).call_tool("sample", {}))
    await tool.started.wait()
    execution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await execution
    assert tool.cancelled.is_set()


async def test_context_write_failure_is_never_marked_retryable(make_context):
    tool = StubTool(
        config=ToolConfig(
            name="sample",
            kind="builtin",
            description="写工具",
            permission="writable",
        ),
        results=[ToolResult.failure("UNAVAILABLE", "结果未知", retryable=True)],
    )
    context = make_context(tool, Principal(name="writer", allow_writes=True))
    result = await context.call_tool("sample", {})
    assert result.error.retryable is False
    assert len(tool.calls) == 1
