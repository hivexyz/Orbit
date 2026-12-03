import asyncio
import os
import signal
import sys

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


def test_cli_validate_blocks_traversal_and_symlink(tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "secret.txt"
    denied.write_text("secret")
    (allowed / "link").symlink_to(denied)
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


async def test_cli_cancel_terminates_child_process(tmp_path):
    pidfile = tmp_path / "child.pid"
    code = (
        "import os,subprocess,sys,time; "
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
        f"open({str(pidfile)!r},'w').write(str(child.pid)); time.sleep(30)"
    )
    execution = asyncio.create_task(cli(tmp_path, code).execute({}))
    try:
        async with asyncio.timeout(2):
            # 子进程通过文件交接 PID，无法直接使用本进程的 asyncio.Event。
            while not pidfile.exists():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        child_pid = int(pidfile.read_text())
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        async with asyncio.timeout(2):
            while True:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                await asyncio.sleep(0.02)
    finally:
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        if pidfile.exists():
            try:
                os.kill(int(pidfile.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
