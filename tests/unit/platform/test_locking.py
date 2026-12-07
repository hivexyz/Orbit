import subprocess
import sys

import pytest

from orbit.platform import locking
from orbit.platform.locking import ProcessFileLock


def competitor(path):
    code = (
        "from pathlib import Path; from orbit.platform.locking import ProcessFileLock; "
        f"lock=ProcessFileLock(Path({str(path)!r})); lock.acquire(); lock.release()"
    )
    return subprocess.run([sys.executable, "-c", code], capture_output=True, timeout=10)


def test_file_lock_is_exclusive_across_instances_and_processes(tmp_path):
    path = tmp_path / "服务.sqlite.lock"
    first, second = ProcessFileLock(path), ProcessFileLock(path)
    first.acquire()
    try:
        with pytest.raises(RuntimeError, match="持有"):
            first.acquire()
        with pytest.raises(BlockingIOError):
            second.acquire()
        blocked = competitor(path)
        assert blocked.returncode != 0
        assert b"BlockingIOError" in blocked.stderr
    finally:
        first.release()
    first.release()
    assert path.exists()  # 保留锁文件，避免不同进程锁住不同 inode。
    second.acquire()
    second.release()
    assert competitor(path).returncode == 0


def test_file_lock_releases_on_permission_failure(tmp_path, monkeypatch):
    path = tmp_path / "private.lock"

    def denied(_):
        raise PermissionError("permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(locking, "restrict_file", denied)
        with pytest.raises(PermissionError):
            ProcessFileLock(path).acquire()
    other = ProcessFileLock(path)
    other.acquire()
    other.release()
