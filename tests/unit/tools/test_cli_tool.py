import asyncio
import os
import sys

import psutil
import pytest

from orbit.config.models import ToolConfig
from orbit.tools.cli import CLITool


def cli(tmp_path, code, **kwargs):
    return CLITool(
        ToolConfig(
            name="sample",
            kind="cli",
            description="测试 CLI",
            command=[sys.executable, "-c", code],
            workdir=str(tmp_path),
            **kwargs,
        )
    )


@pytest.mark.parametrize(
    "code,expected",
    [
        ('print("hello")', {"text": "hello"}),
        ('print("中文输出")', {"text": "中文输出"}),
        ("print('{\"count\": 3}')", {"count": 3}),
    ],
)
async def test_cli_execute_parses_output(tmp_path, code, expected):
    result = await cli(tmp_path, code).execute({})
    assert result.ok
    assert result.output == expected


@pytest.mark.parametrize(
    "code,error",
    [
        ('import sys; print("failed",file=sys.stderr); sys.exit(3)', "CLI_EXIT_ERROR"),
        ('print("x" * 3000)', "OUTPUT_LIMIT"),
        ("import time; time.sleep(30)", "TOOL_TIMEOUT"),
    ],
)
async def test_cli_execute_enforces_limits(tmp_path, code, error):
    result = await cli(tmp_path, code, timeout_seconds=0.2, output_max_bytes=1024).execute({})
    assert result.ok is False
    assert result.error.code == error


def test_cli_validate_blocks_traversal_and_symlink(tmp_path, make_symlink):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "secret.txt"
    denied.write_text("secret", encoding="utf-8")
    make_symlink(allowed / "link", denied)
    tool = cli(
        tmp_path,
        "pass",
        arg_names=["path"],
        path_args=["path"],
        allowed_paths=[str(allowed)],
        input_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    )
    assert tool.validate({"path": "allowed/file.txt"}) == []
    assert tool.validate({"path": "allowed/../secret.txt"})
    assert tool.validate({"path": "allowed/link"})
    assert tool.validate({"path": "--help"})


async def test_cli_argv_does_not_interpret_shell(tmp_path):
    injected = "hello; touch injected"
    tool = cli(
        tmp_path,
        "import sys; print(sys.argv[1])",
        arg_names=["text"],
        input_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
    )
    assert tool.validate({"text": injected}) == []
    result = await tool.execute({"text": injected})
    assert result.output == {"text": injected}
    assert not (tmp_path / "injected").exists()


async def test_cli_does_not_inherit_unlisted_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("UNLISTED_SECRET", "never-inherit")
    tool = cli(tmp_path, 'import os; print(os.getenv("UNLISTED_SECRET", "absent"))')
    assert (await tool.execute({})).output == {"text": "absent"}


@pytest.mark.parametrize("ending", ["cancel", "timeout", "output", "exit"])
async def test_cli_cancel_terminates_child_process(tmp_path, ending):
    pidfile = tmp_path / "child.pid"
    ending_code = (
        "print('x'*5000000,flush=True); time.sleep(30)" if ending == "output" else "time.sleep(30)"
    )
    if ending == "exit":
        ending_code = "sys.exit(0)"
    child_stdio = ",stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL" if ending == "exit" else ""
    code = (
        "import pathlib,subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']"
        + child_stdio
        + "); "
        f"pathlib.Path({str(pidfile)!r}).write_text(str(child.pid)); " + ending_code
    )
    execution = asyncio.create_task(
        cli(tmp_path, code, timeout_seconds=3, output_max_bytes=1024).execute({})
    )
    child = None
    try:
        async with asyncio.timeout(10):
            # 子进程通过文件交接 PID，无法直接使用本进程的 asyncio.Event。
            while not pidfile.exists() or not pidfile.read_text(encoding="utf-8"):  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        child_pid = int(pidfile.read_text(encoding="utf-8"))
        try:
            child = psutil.Process(child_pid)
        except psutil.NoSuchProcess:
            pass
        if ending == "cancel":
            execution.cancel()
            await asyncio.sleep(0)
            execution.cancel()
            with pytest.raises(asyncio.CancelledError):
                await execution
        elif ending == "exit":
            result = await execution
            assert result.ok and result.output == {"text": ""}
        else:
            result = await execution
            assert result.error.code == ("TOOL_TIMEOUT" if ending == "timeout" else "OUTPUT_LIMIT")
        async with asyncio.timeout(5):
            # Linux 已终止但尚未被 init 回收的僵尸也属于停止执行的进程。
            while child and child.is_running():
                try:
                    if child.status() == psutil.STATUS_ZOMBIE:
                        break
                except psutil.NoSuchProcess:
                    break
                await asyncio.sleep(0.02)
    finally:
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        if child:
            try:
                child.kill()
            except psutil.NoSuchProcess:
                pass


async def test_cli_runs_from_unicode_working_directory(tmp_path):
    directory = tmp_path / "中文目录 with spaces"
    directory.mkdir()
    result = await cli(directory, "import pathlib; print(pathlib.Path.cwd().name)").execute({})
    assert result.ok
    assert result.output == {"text": directory.name}


async def test_cli_reports_unavailable_executable(tmp_path):
    tool = cli(tmp_path, "pass")
    tool.config.command = [str(tmp_path / "missing.exe")]
    result = await tool.execute({})
    assert not result.ok
    # Windows 启动器已成功启动后，目标程序不可用以退出码报告。
    assert result.error.code == ("CLI_EXIT_ERROR" if os.name == "nt" else "CLI_START_FAILED")
