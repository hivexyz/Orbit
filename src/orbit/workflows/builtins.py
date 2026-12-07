"""可运行的示例业务流程，新增业务可放在独立模块。"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

from orbit.domain.models import ToolResult
from orbit.workflows.base import Workflow

if TYPE_CHECKING:
    from orbit.agent.context import ExecutionContext


class VersionBriefWorkflow(Workflow):
    name = "version_brief"
    description = "查询运行环境的 Python 版本并生成简报"
    required_tools = ("py_version",)
    input_schema = {"type": "object", "properties": {}, "additionalProperties": False}
    output_schema = {
        "type": "object",
        "properties": {"brief": {"type": "string"}},
        "required": ["brief"],
        "additionalProperties": False,
    }

    async def run(self, context: ExecutionContext, arguments: dict[str, Any]) -> ToolResult:
        result = await context.call_tool("py_version", {})
        if not result.ok:
            return result
        if not isinstance(result.output, dict) or not isinstance(result.output.get("text"), str):
            return ToolResult.failure("SKILL_OUTPUT_INVALID", "版本工具返回格式不符合契约")
        return ToolResult(ok=True, output={"brief": f"当前运行环境：{result.output['text']}"})


class MetricBriefWorkflow(Workflow):
    name = "metric_brief"
    description = "读取公开模拟指标、计算汇总并生成带来源的简报"
    required_tools = ("metric_query", "metric_summary")
    input_schema = {
        "type": "object",
        "properties": {"path": {"type": "string", "minLength": 1}},
        "required": ["path"],
        "additionalProperties": False,
    }
    output_schema = {
        "type": "object",
        "properties": {
            "source": {"type": "string"},
            "brief": {"type": "string"},
            "summary": {
                "type": "object",
                "properties": {
                    "count": {"type": "integer", "minimum": 1},
                    "total": {"type": "number"},
                    "average": {"type": "number"},
                },
                "required": ["count", "total", "average"],
                "additionalProperties": False,
            },
        },
        "required": ["source", "brief", "summary"],
        "additionalProperties": False,
    }

    async def run(self, context: ExecutionContext, arguments: dict[str, Any]) -> ToolResult:
        queried = await context.call_tool("metric_query", arguments)
        if not queried.ok:
            return queried
        if not isinstance(queried.output, dict) or not isinstance(queried.output.get("rows"), list):
            return ToolResult.failure("SKILL_OUTPUT_INVALID", "指标查询结果缺少 rows")
        summary = await context.call_tool("metric_summary", {"rows": queried.output["rows"]})
        if not summary.ok:
            return summary
        count = summary.output["count"]
        total = summary.output["total"]
        return ToolResult(
            ok=True,
            output={
                "source": arguments["path"],
                "summary": summary.output,
                "brief": f"已汇总 {count} 条指标，总计 {total}。",
            },
        )

    def validate_completion(self, output: Any, arguments: dict[str, Any]) -> list[str]:
        issues = super().validate_completion(output, arguments)
        if issues:
            return issues
        if output["source"] != arguments["path"]:
            return ["指标简报的来源与任务输入不一致"]
        if any(not math.isfinite(output["summary"][key]) for key in ("total", "average")):
            return ["指标简报包含非有限结果"]
        return []
