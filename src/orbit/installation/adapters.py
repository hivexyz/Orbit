"""执行引擎适配器：Claude Code、TRAE CLI（traex）与 Codex CLI 通过 Hook 契约接入。"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from orbit.domain.learning import normalize_engine


@dataclass(frozen=True)
class EngineCompatibility:
    engine: str
    versions: str
    status: str
    verified_events: tuple[str, ...]
    limitations: tuple[str, ...]


COMPATIBILITY_MATRIX: tuple[EngineCompatibility, ...] = (
    EngineCompatibility(
        engine="claude-code",
        versions=">=1.0",
        status="supported",
        verified_events=(
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "SessionEnd",
        ),
        limitations=(
            "仅配置 Hook 与受管 Skill 目录，不控制系统 Shell 行为与宿主权限",
            "外部 CLI 不支持按并行会话隔离 Skill 发现目录，需等待会话空闲后切换",
            "无法从 Hook 观察到模型内部思考过程；实际加载未知时保持未知",
        ),
    ),
    EngineCompatibility(
        engine="trae-cli",
        versions=">=0.223",
        status="supported",
        verified_events=(
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "Interrupt",
            "SessionEnd",
        ),
        limitations=(
            "仅配置 ~/.trae/cli/hooks.json 与 ~/.trae/skills，不控制系统 Shell 与宿主权限",
            "外部 CLI 不支持按并行会话隔离 Skill 发现目录，需等待会话空闲后切换",
            "无法从 Hook 观察到模型内部思考过程；实际加载未知时保持未知",
        ),
    ),
    EngineCompatibility(
        engine="codex-cli",
        versions=">=0.172",
        status="supported",
        verified_events=(
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
            "Interrupt",
            "SessionEnd",
        ),
        limitations=(
            "仅配置 ~/.codex/hooks.json 与 ~/.agents/skills，不控制系统 Shell 与宿主权限",
            "Codex 对用户 Hook 有按哈希信任机制；worker 通过 "
            "--dangerously-bypass-hook-trust 运行组件写入的 Hook，交互会话首次需在 Codex 中信任",
            "外部 CLI 不支持按并行会话隔离 Skill 发现目录，需等待会话空闲后切换",
            "Codex 通过提示注入加载 Skill，Hook 无法稳定观测实际加载；used_skills 可能保持未知",
        ),
    ),
)


class EngineAdapter(Protocol):
    engine: str

    @property
    def hook_events(self) -> tuple[str, ...]: ...

    def settings_path(self, config_dir: Path) -> Path: ...

    def skill_dir(self, config_dir: Path, override: str | None = None) -> Path: ...

    def capabilities(self, engine_version: str | None) -> dict[str, Any]: ...

    def call_id(self, payload: dict[str, Any]) -> str | None: ...

    def permission_hint(self, tool_name: str) -> str: ...

    def skill_name_from_tool(self, payload: dict[str, Any]) -> str | None: ...

    def waiting_for(self, event_name: str, payload: dict[str, Any]) -> str | None: ...

    def session_end_anomaly(self, event_kinds: set[str]) -> str | None: ...


class _HookAdapter:
    engine = ""
    _write_tools: frozenset[str] = frozenset()
    _skill_load_observability = "inferred_from_tool_call"

    @property
    def hook_events(self) -> tuple[str, ...]:
        raise NotImplementedError

    def settings_path(self, config_dir: Path) -> Path:
        raise NotImplementedError

    def skill_dir(self, config_dir: Path, override: str | None = None) -> Path:
        raise NotImplementedError

    def config_layout(self) -> dict[str, str]:
        raise NotImplementedError

    def capabilities(self, engine_version: str | None) -> dict[str, Any]:
        compatibility = next(entry for entry in COMPATIBILITY_MATRIX if entry.engine == self.engine)
        version_verified = bool(engine_version)
        return {
            "engine": self.engine,
            "engine_version": engine_version,
            "compatibility": compatibility.status if version_verified else "unknown",
            "version_verified": version_verified,
            "events": list(self.hook_events),
            "config_layout": self.config_layout(),
            "compatibility_matrix": [
                {
                    "engine": entry.engine,
                    "versions": entry.versions,
                    "status": entry.status,
                    "verified_events": list(entry.verified_events),
                    "limitations": list(entry.limitations),
                }
                for entry in COMPATIBILITY_MATRIX
            ],
            "features": {
                "sdk_events": False,
                "hook_events": True,
                "hook_config_merge": True,
                "connectivity_probe": True,
                "cancel": False,
                "resume_mapping": True,
                "skill_version_isolation": False,
                "parallel_session_skill_isolation": False,
                "file_isolation": False,
                "tool_isolation": False,
                "credential_isolation": False,
                "cleanup_managed_files": True,
                "observable_tool_events": True,
            },
            "isolation": {
                "files": False,
                "tools": False,
                "credentials": False,
                "skill_version": False,
            },
            "observable": {
                "hook_events": True,
                "tool_calls": True,
                "skill_load": self._skill_load_observability,
                "model_thinking": False,
            },
        }

    def call_id(self, payload: dict[str, Any]) -> str | None:
        value = payload.get("tool_use_id") or payload.get("call_id")
        return str(value) if value else None

    def permission_hint(self, tool_name: str) -> str:
        return "writable" if tool_name in self._write_tools else "unknown"

    def skill_name_from_tool(self, payload: dict[str, Any]) -> str | None:
        tool_name = str(payload.get("tool_name") or payload.get("name") or "")
        if tool_name.lower() != "skill":
            return None
        tool_input = payload.get("tool_input") or payload.get("input") or {}
        if not isinstance(tool_input, dict):
            return None
        for key in ("skill", "name", "command"):
            value = tool_input.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().split()[0]
        return None

    def waiting_for(self, event_name: str, payload: dict[str, Any]) -> str | None:
        explicit = payload.get("waiting_for")
        if isinstance(explicit, str) and explicit:
            return explicit
        if payload.get("waiting") is True:
            return "unknown"
        if event_name == "Notification":
            kind = str(payload.get("notification_type") or "").lower()
            message = str(payload.get("message") or "").lower()
            if "permission" in kind or "permission" in message or "授权" in message:
                return "permission"
            if "idle" in kind or "input" in kind or "等待" in message or "输入" in message:
                return "input"
        return None

    def session_end_anomaly(self, event_kinds: set[str]) -> str | None:
        """默认不额外限制；子类可识别引擎特有的异常结束模式。"""
        return None


class ClaudeCodeAdapter(_HookAdapter):
    engine = "claude-code"
    _write_tools = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "Bash"})

    @property
    def hook_events(self) -> tuple[str, ...]:
        return (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "SessionEnd",
        )

    def settings_path(self, config_dir: Path) -> Path:
        return config_dir / "settings.json"

    def skill_dir(self, config_dir: Path, override: str | None = None) -> Path:
        return Path(override).expanduser() if override else config_dir / "skills"

    def config_layout(self) -> dict[str, str]:
        return {"hooks": "settings.json", "skills": "skills"}


class TraeCliAdapter(_HookAdapter):
    """TRAE CLI（traex / traecli）Hook 与用户 Skill 目录适配。"""

    engine = "trae-cli"
    _write_tools = frozenset({"Bash", "apply_patch", "Edit", "Write", "MultiEdit", "NotebookEdit"})

    @property
    def hook_events(self) -> tuple[str, ...]:
        return (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "Notification",
            "Stop",
            "Interrupt",
            "SessionEnd",
        )

    @staticmethod
    def _is_cli_dir(config_dir: Path) -> bool:
        return config_dir.name == "cli"

    def settings_path(self, config_dir: Path) -> Path:
        root = config_dir.expanduser()
        if self._is_cli_dir(root):
            return root / "hooks.json"
        return root / "cli" / "hooks.json"

    def skill_dir(self, config_dir: Path, override: str | None = None) -> Path:
        if override:
            return Path(override).expanduser()
        root = config_dir.expanduser()
        if self._is_cli_dir(root):
            return root.parent / "skills"
        return root / "skills"

    def config_layout(self) -> dict[str, str]:
        return {"hooks": "cli/hooks.json", "skills": "skills"}

    def waiting_for(self, event_name: str, payload: dict[str, Any]) -> str | None:
        if event_name == "Notification" and not payload.get("waiting_for"):
            kind = str(payload.get("notification_type") or "").lower()
            message = str(payload.get("message") or "").lower()
            # 非交互 exec 结束后也会发 idle 通知；它不是请求用户输入，不能把 run 标成等待。
            if "idle" in kind or "idle" in message:
                return None
        return super().waiting_for(event_name, payload)


class CodexAdapter(_HookAdapter):
    """Codex CLI Hook 与用户 Skill 目录适配。"""

    engine = "codex-cli"
    _write_tools = frozenset({"Bash", "apply_patch", "Write", "Edit", "MultiEdit", "NotebookEdit"})
    # Codex 的 Skill 通过提示注入/提及加载，不像 Claude 那样稳定经过 Skill 工具调用。
    _skill_load_observability = "unknown"

    @property
    def hook_events(self) -> tuple[str, ...]:
        return (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
            "Interrupt",
            "SessionEnd",
        )

    def settings_path(self, config_dir: Path) -> Path:
        return config_dir.expanduser() / "hooks.json"

    def skill_dir(self, config_dir: Path, override: str | None = None) -> Path:
        if override:
            return Path(override).expanduser()
        root = config_dir.expanduser()
        # Codex 官方用户级 Skill 目录是 ~/.agents/skills；配置目录为 ~/.codex 时
        # 从父目录推导，保证测试环境与默认 home 布局一致。
        if root.name == ".codex":
            return root.parent / ".agents" / "skills"
        return Path.home() / ".agents" / "skills"

    def config_layout(self) -> dict[str, str]:
        return {"hooks": "hooks.json", "skills": "~/.agents/skills"}

    def session_end_anomaly(self, event_kinds: set[str]) -> str | None:
        # 实测 Codex 在 turn.failed 时不会触发 Stop，只发 SessionEnd(reason=other)；
        # 若已有用户回合却没有 Stop，不能把该 trace 当作业务完成。
        if "turn_started" in event_kinds and "turn_stopped" not in event_kinds:
            return "Codex 会话结束时未观察到正常 Stop 事件，回合可能失败或被中断"
        return None


def adapter_for(engine: str) -> EngineAdapter:
    normalized = normalize_engine(engine)
    if normalized == "claude-code":
        return ClaudeCodeAdapter()
    if normalized == "trae-cli":
        return TraeCliAdapter()
    if normalized == "codex-cli":
        return CodexAdapter()
    raise ValueError(f"执行引擎 {engine} 尚未通过兼容性验收")


def fingerprint_files(files: list[dict[str, Any]]) -> str:
    payload = "".join(
        f"{item['path']}\0{item['sha256']}\n" for item in sorted(files, key=lambda x: x["path"])
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_skill_manifest(path: Path) -> dict[str, Any] | None:
    marker = path / ".orbit-managed.json"
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
