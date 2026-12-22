"""接入组件的后台常驻进程启动、守护与 PID 管理。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from datetime import datetime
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


def _write_pid(path: Path, pid: int) -> None:
    path.write_text(str(pid), encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _remove_pid(path: Path, expected_pid: int | None = None) -> None:
    try:
        if expected_pid is not None:
            current = int(path.read_text(encoding="utf-8").strip())
            if current != expected_pid:
                return
        path.unlink()
    except (OSError, ValueError):
        pass


def _log(message: str) -> None:
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"{stamp} [supervisor] {message}", flush=True)


def _terminate_process(process: subprocess.Popen) -> None:
    """终止守护的子进程；Windows 同时结束其子进程树。"""
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired, ProcessLookupError):
        try:
            process.kill()
        except OSError:
            pass


def _sleep_or_stop(stop_event: threading.Event, delay: float) -> bool:
    return stop_event.wait(delay)


def run_supervisor(
    profile: Path,
    state_dir: Path,
    name: str,
    child_args: Sequence[str],
    *,
    restart_delay: float = 1.0,
    max_delay: float = 30.0,
) -> int:
    """守护一个常驻子命令：子进程退出后按退避间隔自动重启。"""
    if not child_args:
        raise ValueError("supervisor 需要子命令")
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    pid_path = state_dir / f"{name}.pid"
    child_pid_path = state_dir / f"{name}.child.pid"
    _write_pid(pid_path, os.getpid())
    child_holder: list[subprocess.Popen | None] = [None]
    stop_event = threading.Event()

    def request_stop(signum: int, frame: Any) -> None:
        # 信号处理器只置位，由主循环终止并回收子进程，避免在 wait 内重入死锁。
        stop_event.set()

    previous_handlers: dict[int, Any] = {}
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, request_stop)
        except (ValueError, OSError):
            pass

    initial_delay = max(0.01, float(restart_delay))
    delay = initial_delay
    try:
        while not stop_event.is_set():
            command = [sys.executable, "-m", "orbit", *child_args, "--profile", str(profile)]
            _log(f"启动 {name}：{' '.join(command)}")
            try:
                child = subprocess.Popen(command, stdin=subprocess.DEVNULL)
            except OSError as exc:
                _log(f"启动 {name} 失败：{exc}")
                returncode: int | None = 1
                elapsed = 0.0
            else:
                child_holder[0] = child
                _write_pid(child_pid_path, child.pid)
                started = time.monotonic()
                returncode = None
                try:
                    while not stop_event.is_set():
                        returncode = child.poll()
                        if returncode is not None:
                            break
                        try:
                            returncode = child.wait(timeout=0.5)
                            break
                        except subprocess.TimeoutExpired:
                            continue
                        except KeyboardInterrupt:
                            stop_event.set()
                            break
                finally:
                    if child.poll() is None:
                        _terminate_process(child)
                        returncode = child.poll()
                    elapsed = time.monotonic() - started
                    child_holder[0] = None
                    _remove_pid(child_pid_path, child.pid)
            if stop_event.is_set():
                break
            if elapsed >= 30.0:
                delay = initial_delay
            _log(f"{name} 已退出（退出码 {returncode}），{delay:.1f} 秒后自动重启")
            try:
                if _sleep_or_stop(stop_event, delay):
                    break
            except KeyboardInterrupt:
                break
            delay = min(max(0.01, float(max_delay)), delay * 2)
    finally:
        active_child = child_holder[0]
        if active_child is not None:
            _terminate_process(active_child)
        _remove_pid(child_pid_path)
        _remove_pid(pid_path, os.getpid())
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
    return 0


def start_background(
    profile: Path,
    state_dir: Path,
    name: str,
    command_args: Sequence[str],
) -> dict[str, Any]:
    """启动带自动重启的后台守护进程；守护进程仍存活时复用，不重复启动。"""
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
                "supervised": True,
                "pid": pid,
                "log": str(log_path),
            }
    command = [
        sys.executable,
        "-m",
        "orbit",
        "supervise",
        "--profile",
        str(profile),
        "--name",
        name,
        "--state-dir",
        str(state_dir),
        "--",
        *command_args,
    ]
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
    _write_pid(pid_path, process.pid)
    return {
        "started": True,
        "supervised": True,
        "pid": process.pid,
        "child_pid_file": str(state_dir / f"{name}.child.pid"),
        "log": str(log_path),
        "command": command,
    }
