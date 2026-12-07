"""子进程所需的最小系统环境；Windows 系统变量与业务凭据分开处理。"""

import os
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath


def child_environment(
    *,
    windows: bool | None = None,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    windows = os.name == "nt" if windows is None else windows
    source = os.environ if source is None else source
    environment = {"LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    if windows:
        normalized = {key.upper(): value for key, value in source.items()}
        system_root = normalized.get("SYSTEMROOT", r"C:\Windows")
        environment.update(
            {
                "SYSTEMROOT": system_root,
                "WINDIR": normalized.get("WINDIR", system_root),
                "PATH": str(PureWindowsPath(system_root) / "System32") + ";" + system_root,
            }
        )
        for key in ("TEMP", "TMP"):
            if key in normalized:
                environment[key] = normalized[key]
    else:
        environment["PATH"] = os.defpath
    return environment


def restrict_file(path: Path) -> None:
    """POSIX 设置所属用户读写；Windows 使用父目录的 NTFS ACL，不冒充 chmod 等价权限。"""
    if os.name != "nt":
        path.chmod(0o600)
