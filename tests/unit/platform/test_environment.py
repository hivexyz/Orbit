import os
from types import SimpleNamespace

import pytest

from orbit.platform import environment
from orbit.platform.environment import child_environment, restrict_file


@pytest.mark.parametrize("windows", [False, True])
def test_child_environment_retains_only_platform_requirements(windows):
    result = child_environment(
        windows=windows,
        source={
            "SystemRoot": r"D:\Windows",
            "windir": r"D:\Windows",
            "temp": r"D:\Temp",
            "TMP": r"D:\Temp",
            "PATH": "untrusted-bin",
            "PYTHONPATH": "untrusted-modules",
            "PRIVATE_TOKEN": "secret",
        },
    )
    assert result["PYTHONIOENCODING"] == "utf-8"
    assert result["PYTHONUTF8"] == "1"
    assert "PRIVATE_TOKEN" not in result and "PYTHONPATH" not in result
    if windows:
        assert result["SYSTEMROOT"] == result["WINDIR"] == r"D:\Windows"
        assert result["PATH"] == r"D:\Windows\System32;D:\Windows"
        assert result["TEMP"] == result["TMP"] == r"D:\Temp"
    else:
        assert result["PATH"] == os.defpath
        assert "SYSTEMROOT" not in result and "TEMP" not in result


def test_child_environment_windows_defaults():
    result = child_environment(windows=True, source={})
    assert result["SYSTEMROOT"] == r"C:\Windows"
    assert result["PATH"] == r"C:\Windows\System32;C:\Windows"


@pytest.mark.parametrize("windows", [False, True])
def test_restrict_file_uses_platform_permission_model(tmp_path, monkeypatch, windows):
    path = tmp_path / "private"
    path.write_bytes(b"private")
    modes = []
    monkeypatch.setattr(environment, "os", SimpleNamespace(name="nt" if windows else "posix"))
    monkeypatch.setattr(type(path), "chmod", lambda self, mode: modes.append(mode))
    restrict_file(path)
    assert modes == ([] if windows else [0o600])
