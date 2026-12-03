import pytest

from orbit.config.models import ToolConfig
from orbit.domain.models import ToolResult
from orbit.skills.builtins import MetricBriefSkill, VersionBriefSkill
from orbit.skills.registry import SkillRegistry
from tests.support.tools import StubTool


async def test_version_skill_validates_tool_output(make_context):
    tool = StubTool(
        config=ToolConfig(name="py_version", kind="builtin", description="测试"),
        results=[ToolResult(ok=True, output={"text": "Python 3.12"})],
    )
    result = await VersionBriefSkill().run(make_context(tool), {})
    assert result.output == {"brief": "当前运行环境：Python 3.12"}


@pytest.mark.parametrize(
    "result,error",
    [
        (ToolResult.failure("UNAVAILABLE", "失败"), "UNAVAILABLE"),
        (ToolResult(ok=True, output={"unexpected": "value"}), "SKILL_OUTPUT_INVALID"),
    ],
)
async def test_version_skill_propagates_failures(make_context, result, error):
    tool = StubTool(
        config=ToolConfig(name="py_version", kind="builtin", description="测试"), results=[result]
    )
    output = await VersionBriefSkill().run(make_context(tool), {})
    assert output.error.code == error


async def test_metric_skill_rejects_missing_rows(make_context):
    tool = StubTool(
        config=ToolConfig(name="metric_query", kind="builtin", description="测试"),
        results=[ToolResult(ok=True, output={})],
    )
    result = await MetricBriefSkill().run(make_context(tool), {})
    assert result.error.code == "SKILL_OUTPUT_INVALID"


def test_skill_registry_requires_unique_names():
    registry = SkillRegistry()
    registry.register(VersionBriefSkill())
    with pytest.raises(ValueError, match="已注册"):
        registry.register(VersionBriefSkill())
