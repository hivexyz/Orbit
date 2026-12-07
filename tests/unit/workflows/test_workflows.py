import pytest

from orbit.config.models import ToolConfig
from orbit.domain.models import ToolResult
from orbit.workflows.builtins import MetricBriefWorkflow, VersionBriefWorkflow
from orbit.workflows.registry import WorkflowRegistry
from tests.support.tools import StubTool


async def test_version_workflow_validates_tool_output(make_context):
    tool = StubTool(
        config=ToolConfig(name="py_version", kind="builtin", description="测试"),
        results=[ToolResult(ok=True, output={"text": "Python 3.12"})],
    )
    result = await VersionBriefWorkflow().run(make_context(tool), {})
    assert result.output == {"brief": "当前运行环境：Python 3.12"}


@pytest.mark.parametrize(
    "result,error",
    [
        (ToolResult.failure("UNAVAILABLE", "失败"), "UNAVAILABLE"),
        (ToolResult(ok=True, output={"unexpected": "value"}), "SKILL_OUTPUT_INVALID"),
    ],
)
async def test_version_workflow_propagates_failures(make_context, result, error):
    tool = StubTool(
        config=ToolConfig(name="py_version", kind="builtin", description="测试"), results=[result]
    )
    output = await VersionBriefWorkflow().run(make_context(tool), {})
    assert output.error.code == error


async def test_metric_workflow_rejects_missing_rows(make_context):
    tool = StubTool(
        config=ToolConfig(name="metric_query", kind="builtin", description="测试"),
        results=[ToolResult(ok=True, output={})],
    )
    result = await MetricBriefWorkflow().run(make_context(tool), {})
    assert result.error.code == "SKILL_OUTPUT_INVALID"


def test_workflow_registry_requires_unique_names():
    registry = WorkflowRegistry()
    registry.register(VersionBriefWorkflow())
    with pytest.raises(ValueError, match="已注册"):
        registry.register(VersionBriefWorkflow())
