"""组件组装边界：根据配置选择工具后端。"""

from collections.abc import Callable

from orbit.config.models import ToolConfig
from orbit.config.settings import Settings
from orbit.tools.base import Tool, ToolRegistry
from orbit.tools.builtin import MetricSummaryTool
from orbit.tools.cli import CLITool
from orbit.tools.mcp import MCPTool


def build_tools(
    settings: Settings,
    factories: dict[str, Callable[[ToolConfig], Tool]] | None = None,
) -> ToolRegistry:
    backends: dict[str, Callable[[ToolConfig], Tool]] = {"cli": CLITool, "mcp": MCPTool}
    backends.update(factories or {})
    registry = ToolRegistry()
    registry.register(MetricSummaryTool())
    for config in settings.tools:
        if config.kind not in backends:
            raise ValueError(f"未注册工具后端 {config.kind}")
        registry.register(backends[config.kind](config))
    return registry
