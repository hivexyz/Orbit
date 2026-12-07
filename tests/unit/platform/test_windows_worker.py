import subprocess
import sys
from pathlib import Path

import pytest

from orbit.platform import windows_worker


@pytest.mark.parametrize(
    "handshake,code,expected_code,expected_output",
    [
        (b"", "print('must not run')", 125, b""),
        (b"X", "print('must not run')", 125, b""),
        (b"G", "print('ready')", 0, b"ready"),
        (b"G", "import sys; sys.exit(3)", 3, b""),
    ],
)
def test_windows_worker_requires_handshake_and_preserves_exit_code(
    tmp_path, handshake, code, expected_code, expected_output
):
    # 在每个平台执行同一个可信启动器，验证实际命令不会在握手前运行。
    result = subprocess.run(
        [sys.executable, "-I", str(Path(windows_worker.__file__)), sys.executable, "-c", code],
        input=handshake,
        capture_output=True,
        cwd=tmp_path,
        timeout=10,
    )
    assert result.returncode == expected_code
    assert result.stdout.strip() == expected_output


def test_windows_worker_reports_missing_executable(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", str(Path(windows_worker.__file__)), str(tmp_path / "missing.exe")],
        input=b"G",
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == 127
