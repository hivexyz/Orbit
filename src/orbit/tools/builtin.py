import math
from typing import Any

from orbit.config.models import ToolConfig
from orbit.domain.models import ToolResult
from orbit.tools.base import Tool


class MetricSummaryTool(Tool):
    def __init__(self) -> None:
        # 内置工具也使用相同的权限、校验、超时和轨迹入口。
        super().__init__(
            ToolConfig(
                name="metric_summary",
                kind="builtin",
                description="计算公开指标的总计和均值",
                idempotent=True,
                input_schema={
                    "type": "object",
                    "properties": {
                        "rows": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 10000,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "value": {"type": "number"},
                                },
                                "required": ["name", "value"],
                                "additionalProperties": False,
                            },
                        }
                    },
                    "required": ["rows"],
                    "additionalProperties": False,
                },
            )
        )

    async def execute(self, payload: dict[str, Any]) -> ToolResult:
        try:
            return ToolResult(ok=True, output=summarize_rows(payload["rows"]))
        except (ValueError, OverflowError):
            return ToolResult.failure("INVALID_METRIC", "指标无法汇总为有限数值")


def summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    values = [float(row["value"]) for row in rows]
    if not values or any(not math.isfinite(value) for value in values):
        raise ValueError("指标必须是非空的有限数值列表")
    total = math.fsum(values)
    if not math.isfinite(total):
        raise ValueError("指标汇总超出有限数值范围")
    return {"count": len(values), "total": total, "average": total / len(values)}
