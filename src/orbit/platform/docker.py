"""Docker 控制端点属于宿主平台，容器内部仍使用 Linux 路径与用户。"""

import os
import re
from pathlib import Path


def docker_endpoint(value: str | None = None, *, windows: bool | None = None) -> str:
    windows = os.name == "nt" if windows is None else windows
    if windows:
        value = value or "npipe:////./pipe/docker_engine"
        normalized = value.replace("\\", "/")
        if not re.fullmatch(r"npipe:////\./pipe/[A-Za-z0-9_.-]+", normalized):
            raise ValueError("Windows Docker 挂载后端只允许本机 named pipe")
        return normalized
    if value:
        if not value.startswith("unix:///") or any(char in value for char in ("\n", "\r", "\x00")):
            raise ValueError("Docker 挂载后端只支持本机 Unix socket")
        return value
    desktop = Path.home() / ".docker/run/docker.sock"
    return "unix://" + str(desktop if desktop.exists() else Path("/var/run/docker.sock"))


def container_user(*, windows: bool | None = None) -> str:
    windows = os.name == "nt" if windows is None else windows
    if windows:
        return "65534:65534"
    getuid, getgid = getattr(os, "getuid", None), getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        raise OSError("当前平台不提供 POSIX 用户 ID")
    return f"{getuid() or 65534}:{getgid() or 65534}"
