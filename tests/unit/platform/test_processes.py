import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from orbit.platform import processes
from orbit.platform.environment import child_environment
from orbit.platform.processes import finish_cleanup, spawn_process_tree


async def test_process_tree_drains_large_output_without_deadlock(tmp_path):
    tree = await spawn_process_tree(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('x'*500000); sys.stderr.write('y'*500000)",
        ],
        cwd=str(tmp_path),
        env=child_environment(),
        output_limit=1024,
    )
    try:
        async with asyncio.timeout(10):
            assert await tree.wait_discard_output() == 0
    finally:
        await finish_cleanup(tree)


async def test_finish_cleanup_survives_repeated_cancellation():
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def close():
        started.set()
        await release.wait()
        closed.set()

    task = asyncio.create_task(finish_cleanup(SimpleNamespace(close=close)))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not closed.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


@pytest.mark.parametrize("failure", [None, "create", "assign", "handshake"])
async def test_windows_spawn_assigns_job_before_unblocking_command(tmp_path, monkeypatch, failure):
    events = []
    process = SimpleNamespace(
        pid=123,
        stdin=SimpleNamespace(
            write=lambda value: events.append(("handshake", value)),
            drain=AsyncMock(side_effect=OSError("pipe") if failure == "handshake" else None),
            close=MagicMock(),
        ),
        kill=MagicMock(),
        wait=AsyncMock(return_value=1),
    )
    job = MagicMock()

    def assign(pid):
        events.append(("assign", pid))
        if failure == "assign":
            raise OSError("assign")

    job.assign.side_effect = assign
    create = AsyncMock(
        return_value=process, side_effect=OSError("create") if failure == "create" else None
    )
    monkeypatch.setattr(processes, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(processes, "WindowsJob", lambda: job)
    monkeypatch.setattr(processes.asyncio, "create_subprocess_exec", create)
    command = [sys.executable, "-c", "pass"]
    if failure:
        with pytest.raises(OSError):
            await spawn_process_tree(command, cwd=str(tmp_path), env={})
        job.close.assert_called_once()
        if failure != "create":
            process.kill.assert_called_once()
            process.wait.assert_awaited_once()
        if failure in {"create", "assign"}:
            assert not any(item[0] == "handshake" for item in events)
    else:
        tree = await spawn_process_tree(command, cwd=str(tmp_path), env={})
        assert tree.process is process and tree.job is job
        assert events == [("assign", 123), ("handshake", b"G")]
        args = create.call_args.args
        assert args[0] == sys.executable and args[1] == "-I"
        assert args[2].endswith("windows_worker.py")
        assert create.call_args.kwargs["creationflags"] == 0x08000200


@pytest.mark.parametrize("suffix", [".bat", ".CMD"])
async def test_windows_spawn_rejects_implicit_shell(tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(processes, "os", SimpleNamespace(name="nt"))
    with pytest.raises(OSError, match="shell"):
        await spawn_process_tree([str(tmp_path / ("tool" + suffix))], cwd=None, env={})


@pytest.mark.skipif(os.name != "nt", reason="必须使用真实 Windows 内核验证 Job Object")
async def test_windows_job_kills_descendants_when_owner_process_crashes(tmp_path):
    import psutil

    pidfile = tmp_path / "descendant.pid"
    target = (
        "import pathlib,os,time; "
        f"pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); time.sleep(60)"
    )
    owner_code = (
        "import asyncio,sys; from orbit.platform.processes import spawn_process_tree; "
        "from orbit.platform.environment import child_environment; "
        f"tree=asyncio.run(spawn_process_tree([sys.executable,'-c',{target!r}],"
        "cwd=None,env=child_environment())); "
        "import time; time.sleep(60)"
    )
    owner = await asyncio.create_subprocess_exec(sys.executable, "-c", owner_code)
    descendant = None
    try:
        async with asyncio.timeout(10):
            while not pidfile.exists() or not pidfile.read_text(encoding="utf-8"):  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        descendant = psutil.Process(int(pidfile.read_text(encoding="utf-8")))
        owner.kill()
        await owner.wait()
        async with asyncio.timeout(5):
            while descendant.is_running():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
    finally:
        if owner.returncode is None:
            owner.kill()
            await owner.wait()
        if descendant and descendant.is_running():
            descendant.kill()
