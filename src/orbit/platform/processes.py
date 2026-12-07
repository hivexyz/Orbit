"""跨平台创建和回收进程树；Windows 命令不能抢跑到 Job 绑定之前。"""

import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Sequence
from pathlib import Path

from orbit.platform.windows_job import WindowsJob


class ProcessTree:
    def __init__(self, process: asyncio.subprocess.Process, job: WindowsJob | None = None) -> None:
        self.process = process
        self.job = job

    async def close(self) -> None:
        if self.job:
            self.job.close()
        else:
            killpg = getattr(os, "killpg", None)
            sigkill = getattr(signal, "SIGKILL", None)
            if killpg is None or sigkill is None:
                raise OSError("当前平台缺少进程组接口，必须使用 Windows Job Object")
            with contextlib.suppress(ProcessLookupError):
                killpg(self.process.pid, sigkill)

        await self.wait_discard_output()

    async def wait_discard_output(self) -> int:
        """无需返回输出时按块排空管道，避免缓冲区占满导致 wait() 无法完成。"""

        async def drain(stream: asyncio.StreamReader | None) -> None:
            if stream:
                while await stream.read(4096):
                    pass

        await asyncio.gather(drain(self.process.stdout), drain(self.process.stderr))
        return await self.process.wait()


async def spawn_process_tree(
    command: list[str], *, cwd: str | None, env: dict[str, str], output_limit: int = 65536
) -> ProcessTree:
    if os.name != "nt":
        posix_process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=output_limit,
            start_new_session=True,
        )
        return ProcessTree(posix_process)
    if Path(command[0]).suffix.lower() in {".bat", ".cmd"}:
        raise OSError("批处理文件会隐式使用 shell，请配置明确的 exe 和脚本参数")
    job = WindowsJob()
    process: asyncio.subprocess.Process | None = None
    try:
        worker = Path(__file__).with_name("windows_worker.py")
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(worker),
            *command,
            stdin=asyncio.subprocess.PIPE,
            creationflags=0x00000200 | 0x08000000,  # 独立进程组且不创建控制台窗口。
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=output_limit,
        )
        job.assign(process.pid)
        assert process.stdin is not None
        process.stdin.write(b"G")
        await process.stdin.drain()
        process.stdin.close()
        return ProcessTree(process, job)
    except BaseException:
        job.close()
        if process:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        raise


async def finish_cleanup(tree: ProcessTree, *, readers: Sequence[asyncio.Task[bytes]] = ()) -> None:
    async def close() -> None:
        # 先停止原读取任务再接管管道；整个交接过程同样需要抵抗重复取消。
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        await tree.close()

    cleanup = asyncio.create_task(close())
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    if cancelled:
        raise asyncio.CancelledError
