"""跨平台开机/登录自启动：Windows 计划任务、macOS LaunchAgent 与 Linux systemd user。"""

from __future__ import annotations

import getpass
import json
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROLE_CHILDREN: dict[str, tuple[str, ...]] = {
    "worker": ("work",),
    "sync": ("sync", "--watch"),
}


@dataclass(frozen=True)
class ServiceDefinition:
    role: str
    label: str
    command: tuple[str, ...]
    log_path: Path
    working_dir: Path


def resolve_roles(role: str) -> tuple[str, ...]:
    if role == "all":
        return ("worker", "sync")
    if role in ROLE_CHILDREN:
        return (role,)
    raise ValueError(f"不支持的服务角色：{role}")


def _sanitize(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", value).strip("-")
    return cleaned or "default"


def _installation_id(profile: Path) -> str:
    try:
        data = json.loads(profile.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            value = data.get("installation_id")
            if isinstance(value, str) and value.strip():
                return value.strip()
    except (OSError, ValueError):
        pass
    return profile.stem or "profile"


def _service_label(profile: Path, role: str, system: str) -> str:
    ident = _sanitize(_installation_id(profile))
    role = _sanitize(role)
    if system == "Windows":
        return f"Orbit-{ident}-{role}"
    if system == "Darwin":
        return f"com.orbit.agent.{ident}.{role}"
    return f"orbit-agent-{ident}-{role}"


def service_definitions(
    profile: Path,
    state_dir: Path,
    roles: Sequence[str],
    *,
    system: str | None = None,
    working_dir: Path | None = None,
) -> list[ServiceDefinition]:
    system = system or platform.system()
    profile = profile.expanduser().resolve()
    state_dir = state_dir.expanduser().resolve()
    cwd = (working_dir or Path.cwd()).resolve()
    definitions: list[ServiceDefinition] = []
    for role in roles:
        child_args = ROLE_CHILDREN[role]
        command = (
            sys.executable,
            "-m",
            "orbit",
            "supervise",
            "--profile",
            str(profile),
            "--name",
            role,
            "--state-dir",
            str(state_dir),
            "--",
            *child_args,
        )
        definitions.append(
            ServiceDefinition(
                role=role,
                label=_service_label(profile, role, system),
                command=command,
                log_path=state_dir / f"{role}.log",
                working_dir=cwd,
            )
        )
    return definitions


# ---------------------------------------------------------------- Windows


def _windows_script(definition: ServiceDefinition) -> str:
    command_line = subprocess.list2cmdline(list(definition.command))
    return (
        "@echo off\r\n"
        f'cd /d "{definition.working_dir}"\r\n'
        f'{command_line} >> "{definition.log_path}" 2>&1\r\n'
    )


def _windows_install(definition: ServiceDefinition, state_dir: Path) -> dict[str, Any]:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    script = state_dir / f"{definition.role}.service.cmd"
    script.write_text(_windows_script(definition), encoding="utf-8")
    completed = subprocess.run(
        [
            "schtasks",
            "/Create",
            "/TN",
            definition.label,
            "/TR",
            str(script),
            "/SC",
            "ONLOGON",
            "/RL",
            "LIMITED",
            "/F",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "schtasks 创建失败"
        raise RuntimeError(detail)
    return {
        "role": definition.role,
        "installed": True,
        "manager": "schtasks",
        "label": definition.label,
        "script": str(script),
        "startup": "onlogon",
    }


def _windows_uninstall(definition: ServiceDefinition, state_dir: Path) -> dict[str, Any]:
    completed = subprocess.run(
        ["schtasks", "/Delete", "/TN", definition.label, "/F"],
        capture_output=True,
        text=True,
        check=False,
    )
    script = state_dir / f"{definition.role}.service.cmd"
    script.unlink(missing_ok=True)
    removed = completed.returncode == 0
    detail = "" if removed else (completed.stderr.strip() or completed.stdout.strip())
    return {
        "role": definition.role,
        "removed": removed,
        "manager": "schtasks",
        "label": definition.label,
        "detail": detail,
    }


def _windows_status(definition: ServiceDefinition) -> dict[str, Any]:
    completed = subprocess.run(
        ["schtasks", "/Query", "/TN", definition.label],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "role": definition.role,
        "installed": completed.returncode == 0,
        "manager": "schtasks",
        "label": definition.label,
    }


# ---------------------------------------------------------------- macOS


def _launchd_path(label: str) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def _launchd_payload(definition: ServiceDefinition) -> dict[str, Any]:
    return {
        "Label": definition.label,
        "ProgramArguments": list(definition.command),
        "WorkingDirectory": str(definition.working_dir),
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(definition.log_path),
        "StandardErrorPath": str(definition.log_path),
        "ThrottleInterval": 5,
    }


def _launchd_install(definition: ServiceDefinition) -> dict[str, Any]:
    path = _launchd_path(definition.label)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        plistlib.dump(_launchd_payload(definition), stream)
    domain = f"gui/{os.getuid()}"
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{definition.label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    completed = subprocess.run(
        ["launchctl", "bootstrap", domain, str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        fallback = subprocess.run(
            ["launchctl", "load", "-w", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if fallback.returncode != 0:
            detail = (
                completed.stderr.strip()
                or completed.stdout.strip()
                or fallback.stderr.strip()
                or "launchctl 加载失败"
            )
            raise RuntimeError(detail)
    return {
        "role": definition.role,
        "installed": True,
        "manager": "launchd",
        "label": definition.label,
        "plist": str(path),
        "startup": "login",
    }


def _launchd_uninstall(definition: ServiceDefinition) -> dict[str, Any]:
    path = _launchd_path(definition.label)
    domain = f"gui/{os.getuid()}"
    subprocess.run(
        ["launchctl", "bootout", f"{domain}/{definition.label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    existed = path.exists()
    path.unlink(missing_ok=True)
    return {
        "role": definition.role,
        "removed": existed,
        "manager": "launchd",
        "label": definition.label,
        "plist": str(path),
    }


def _launchd_status(definition: ServiceDefinition) -> dict[str, Any]:
    path = _launchd_path(definition.label)
    domain = f"gui/{os.getuid()}"
    completed = subprocess.run(
        ["launchctl", "print", f"{domain}/{definition.label}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "role": definition.role,
        "installed": path.exists(),
        "loaded": completed.returncode == 0,
        "manager": "launchd",
        "label": definition.label,
        "plist": str(path),
    }


# ---------------------------------------------------------------- Linux


def _systemd_unit_name(definition: ServiceDefinition) -> str:
    return f"{definition.label}.service"


def _systemd_path(definition: ServiceDefinition) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / _systemd_unit_name(definition)


def _systemd_quote(value: str) -> str:
    escaped = value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    if any(ch.isspace() for ch in value) or '"' in value or "\\" in value or "%" in value:
        return f'"{escaped}"'
    return escaped


def _systemd_unit(definition: ServiceDefinition) -> str:
    exec_start = " ".join(_systemd_quote(arg) for arg in definition.command)
    lines = [
        "[Unit]",
        f"Description=Orbit {definition.role} ({definition.label})",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={_systemd_quote(str(definition.working_dir))}",
        f"ExecStart={exec_start}",
        "Restart=always",
        "RestartSec=5",
        f"StandardOutput=append:{definition.log_path}",
        f"StandardError=append:{definition.log_path}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _enable_linger() -> dict[str, Any]:
    if shutil.which("loginctl") is None:
        return {"enabled": False, "error": "未找到 loginctl"}
    user = getpass.getuser()
    completed = subprocess.run(
        ["loginctl", "enable-linger", user],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return {
            "enabled": False,
            "error": completed.stderr.strip() or completed.stdout.strip() or "enable-linger 失败",
        }
    return {"enabled": True, "user": user}


def _systemd_install(definition: ServiceDefinition) -> dict[str, Any]:
    if shutil.which("systemctl") is None:
        raise RuntimeError("未找到 systemctl；Linux 自启动需要 systemd user 会话")
    path = _systemd_path(definition)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_systemd_unit(definition), encoding="utf-8")
    unit_name = _systemd_unit_name(definition)
    subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    completed = subprocess.run(
        ["systemctl", "--user", "enable", "--now", unit_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "systemctl enable 失败"
        raise RuntimeError(detail)
    return {
        "role": definition.role,
        "installed": True,
        "manager": "systemd",
        "label": definition.label,
        "unit": str(path),
        "startup": "boot",
        "linger": _enable_linger(),
    }


def _systemd_uninstall(definition: ServiceDefinition) -> dict[str, Any]:
    path = _systemd_path(definition)
    unit_name = _systemd_unit_name(definition)
    subprocess.run(
        ["systemctl", "--user", "disable", "--now", unit_name],
        capture_output=True,
        text=True,
        check=False,
    )
    existed = path.exists()
    path.unlink(missing_ok=True)
    subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "role": definition.role,
        "removed": existed,
        "manager": "systemd",
        "label": definition.label,
        "unit": str(path),
    }


def _systemd_status(definition: ServiceDefinition) -> dict[str, Any]:
    path = _systemd_path(definition)
    unit_name = _systemd_unit_name(definition)
    enabled = subprocess.run(
        ["systemctl", "--user", "is-enabled", unit_name],
        capture_output=True,
        text=True,
        check=False,
    )
    active = subprocess.run(
        ["systemctl", "--user", "is-active", unit_name],
        capture_output=True,
        text=True,
        check=False,
    )
    return {
        "role": definition.role,
        "installed": path.exists(),
        "enabled": enabled.returncode == 0 and enabled.stdout.strip() == "enabled",
        "active": active.returncode == 0 and active.stdout.strip() == "active",
        "manager": "systemd",
        "label": definition.label,
        "unit": str(path),
    }


# ---------------------------------------------------------------- 公共入口


def _backend(system: str) -> tuple[Any, Any, Any]:
    if system == "Windows":
        return _windows_install, _windows_uninstall, _windows_status
    if system == "Darwin":
        return _launchd_install, _launchd_uninstall, _launchd_status
    if system == "Linux":
        return _systemd_install, _systemd_uninstall, _systemd_status
    raise RuntimeError(f"当前系统不支持自动启动注册：{system}")


def install_services(
    profile: Path,
    state_dir: Path,
    roles: Sequence[str],
    *,
    system: str | None = None,
    working_dir: Path | None = None,
) -> dict[str, Any]:
    system = system or platform.system()
    installer, _, _ = _backend(system)
    definitions = service_definitions(
        profile, state_dir, roles, system=system, working_dir=working_dir
    )
    results = []
    for definition in definitions:
        if system == "Windows":
            results.append(installer(definition, state_dir))
        else:
            results.append(installer(definition))
    return {"system": system, "services": results}


def uninstall_services(
    profile: Path,
    state_dir: Path,
    roles: Sequence[str],
    *,
    system: str | None = None,
) -> dict[str, Any]:
    system = system or platform.system()
    _, uninstaller, _ = _backend(system)
    definitions = service_definitions(profile, state_dir, roles, system=system)
    results = []
    for definition in definitions:
        if system == "Windows":
            results.append(uninstaller(definition, state_dir))
        else:
            results.append(uninstaller(definition))
    return {"system": system, "services": results}


def service_status(
    profile: Path,
    state_dir: Path,
    roles: Sequence[str],
    *,
    system: str | None = None,
) -> dict[str, Any]:
    system = system or platform.system()
    _, _, checker = _backend(system)
    definitions = service_definitions(profile, state_dir, roles, system=system)
    return {
        "system": system,
        "services": [checker(definition) for definition in definitions],
    }
