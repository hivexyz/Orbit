"""接入组件的后台常驻进程启动与 PID 管理。"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        completed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            check=False,
        )
        return str(pid) in completed.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start_background(
    profile: Path,
    state_dir: Path,
    name: str,
    command_args: Sequence[str],
) -> dict[str, Any]:
    """启动独立后台进程；PID 仍存活时复用，不重复启动。"""
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    pid_path = state_dir / f"{name}.pid"
    log_path = state_dir / f"{name}.log"
    if pid_path.exists():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            pid = 0
        if pid and _pid_alive(pid):
            return {
                "started": False,
                "already_running": True,
                "pid": pid,
                "log": str(log_path),
            }
    command = [sys.executable, "-m", "orbit", *command_args, "--profile", str(profile)]
    kwargs: dict[str, Any] = {
        "cwd": str(Path.cwd()),
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        ) | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab") as log:
        kwargs["stdout"] = log
        process = subprocess.Popen(command, **kwargs)
    pid_path.write_text(str(process.pid), encoding="utf-8")
    try:
        pid_path.chmod(0o600)
    except OSError:
        pass
    return {
        "started": True,
        "pid": process.pid,
        "log": str(log_path),
        "command": command,
    }
