"""工具访问与写操作权限校验。"""

from orbit.config.models import ToolConfig
from orbit.domain.models import Principal
from orbit.security.exceptions import AccessDenied


def authorize(principal: Principal, tool: ToolConfig) -> None:
    if "*" not in principal.allowed_tools and tool.name not in principal.allowed_tools:
        raise AccessDenied(f"没有工具 {tool.name} 的调用权限")
    if tool.permission == "writable" and not principal.allow_writes:
        raise AccessDenied("当前调用方没有写操作权限")
