"""跨进程排他文件锁，锁文件持续存在，避免删除重建导致双实例。"""

from pathlib import Path

import portalocker

from orbit.platform.environment import restrict_file


class ProcessFileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = portalocker.Lock(
            str(path), mode="a+b", timeout=0, flags=portalocker.LOCK_EX | portalocker.LOCK_NB
        )
        self._held = False

    def acquire(self) -> None:
        if self._held:
            raise RuntimeError("文件锁已被当前实例持有")
        try:
            self._lock.acquire()
        except portalocker.exceptions.LockException as exc:
            raise BlockingIOError("已有服务实例持有这个数据库") from exc
        self._held = True
        try:
            restrict_file(self.path)
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self._held:
            self._lock.release()
            self._held = False
