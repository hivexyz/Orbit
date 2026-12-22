"""Orbit 接入组件：在用户执行环境中配置采集、缓冲、同步与受管 Skill 安装。"""

from orbit.installation.adapters import ClaudeCodeAdapter, CodexAdapter, adapter_for
from orbit.installation.component import InstallationComponent

__all__ = ["ClaudeCodeAdapter", "CodexAdapter", "InstallationComponent", "adapter_for"]
