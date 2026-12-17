"""合并与移除引擎 Hook 配置：只维护 Orbit 自有条目并保留用户配置。"""

import copy
import json
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


@dataclass
class HookMergeResult:
    changed: bool
    settings_path: str
    backup_path: str | None = None
    installed_events: list[str] = field(default_factory=list)
    removed_entries: int = 0


def _is_managed(entry: Any, marker: str) -> bool:
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    return isinstance(command, str) and marker in command


def _strip_managed(
    config: dict[str, Any], marker: str
) -> tuple[dict[str, Any], int, dict[str, int]]:
    updated = copy.deepcopy(config)
    hooks = updated.get("hooks")
    if hooks is None:
        return updated, 0, {}
    if not isinstance(hooks, dict):
        raise ValueError("已有配置中的 hooks 不是对象，未做修改")
    removed = 0
    removed_by_event: dict[str, int] = {}
    for event_name in list(hooks.keys()):
        entries = hooks[event_name]
        if not isinstance(entries, list):
            raise ValueError(f"已有配置中 hooks.{event_name} 不是数组，未做修改")
        new_entries: list[Any] = []
        for matcher_entry in entries:
            if not isinstance(matcher_entry, dict):
                new_entries.append(matcher_entry)
                continue
            inner = matcher_entry.get("hooks")
            if not isinstance(inner, list):
                new_entries.append(matcher_entry)
                continue
            kept = [item for item in inner if not _is_managed(item, marker)]
            count = len(inner) - len(kept)
            if count:
                removed += count
                removed_by_event[event_name] = removed_by_event.get(event_name, 0) + count
            if kept:
                if count:
                    changed_entry = copy.deepcopy(matcher_entry)
                    changed_entry["hooks"] = kept
                    new_entries.append(changed_entry)
                else:
                    new_entries.append(matcher_entry)
            elif count == 0:
                new_entries.append(matcher_entry)
            # 仅由 Orbit 条目构成的空 matcher 直接移除；用户原有空条目保持不动。
        if new_entries:
            hooks[event_name] = new_entries
        else:
            hooks.pop(event_name, None)
    return updated, removed, removed_by_event


def _write_config(path: Path, config: dict[str, Any], backup_dir: Path) -> str | None:
    backup_path: str | None = None
    if path.exists():
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
        backup = backup_dir / f"{stamp}-{path.name}"
        shutil.copy2(path, backup)
        try:
            backup.chmod(0o600)
        except OSError:
            pass
        backup_path = str(backup)
        mode = path.stat().st_mode & 0o777
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        mode = 0o600
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(config, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise
    return backup_path


def _read_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8")
    if len(raw.encode()) > 1024 * 1024:
        raise ValueError("Hook 配置文件超过 1 MiB，未做修改")
    data = json.loads(raw) if raw.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("Hook 配置文件顶层必须是对象，未做修改")
    return data


def merge_managed_hooks(
    settings_path: Path,
    *,
    events: list[str],
    command_builder: Callable[[str], str],
    marker: str,
    backup_dir: Path,
    matcher: str = "",
) -> HookMergeResult:
    """幂等合并 Orbit Hook；重复执行不会产生重复条目，改动前备份原文件。"""
    original = _read_config(settings_path)
    updated, _, _ = _strip_managed(original, marker)
    hooks = updated.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("已有配置中的 hooks 不是对象，未做修改")
    for event_name in events:
        entries = hooks.get(event_name)
        if entries is None:
            entries = []
            hooks[event_name] = entries
        if not isinstance(entries, list):
            raise ValueError(f"已有配置中 hooks.{event_name} 不是数组，未做修改")
        entries.append(
            {
                "matcher": matcher,
                "hooks": [{"type": "command", "command": command_builder(event_name)}],
            }
        )
    if updated == original:
        return HookMergeResult(
            changed=False,
            settings_path=str(settings_path),
            installed_events=list(events),
        )
    backup_path = _write_config(settings_path, updated, backup_dir)
    return HookMergeResult(
        changed=True,
        settings_path=str(settings_path),
        backup_path=backup_path,
        installed_events=list(events),
    )


def remove_managed_hooks(
    settings_path: Path,
    *,
    marker: str,
    backup_dir: Path,
) -> HookMergeResult:
    """只移除 Orbit 自有条目，保留用户已有配置和后续修改。"""
    original = _read_config(settings_path)
    updated, removed, removed_by_event = _strip_managed(original, marker)
    if updated == original:
        return HookMergeResult(changed=False, settings_path=str(settings_path))
    backup_path = _write_config(settings_path, updated, backup_dir)
    return HookMergeResult(
        changed=True,
        settings_path=str(settings_path),
        backup_path=backup_path,
        removed_entries=removed,
        installed_events=sorted(removed_by_event),
    )
