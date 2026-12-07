import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orbit.config.models import ToolConfig
from orbit.platform.docker import docker_endpoint
from orbit.platform.processes import spawn_process_tree
from orbit.tools import docker
from orbit.tools.cli import CLITool
from orbit.tools.docker import DockerCLIBackend


def test_docker_command_uses_linux_paths_and_non_root_user(tmp_path):
    data = tmp_path / "中文数据"
    data.mkdir()
    source = data / "输入.csv"
    source.touch()
    tool = CLITool(
        ToolConfig(
            name="read",
            kind="cli",
            description="读取容器数据",
            command=[sys.executable, "-c", "pass"],
            workdir=str(tmp_path),
            allowed_paths=[str(data.resolve())],
            arg_names=["path"],
            path_args=["path"],
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        )
    )
    backend = DockerCLIBackend("python:3.11-slim", executable=sys.executable)
    command = backend.command(tool, {"path": str(source)}, "orbit-test", tmp_path / "env")
    assert command[-1] == "/orbit/data/0/输入.csv"
    assert command[command.index("--user") + 1] != "0:0"
    assert "/usr/local/bin/python" in command
    assert f"type=bind,src={data.resolve()},dst=/orbit/data/0,readonly" in command
    tool.config.allowed_paths = [str(Path(tmp_path.anchor))]
    with pytest.raises(ValueError, match="普通文件|内部工作目录"):
        backend.command(tool, {"path": str(source)}, "orbit-test", tmp_path / "env")


def test_docker_client_windows_environment_supports_local_named_pipe(tmp_path, monkeypatch):
    monkeypatch.setattr(docker, "os", SimpleNamespace(name="nt", access=lambda *args: True, X_OK=1))
    monkeypatch.setattr(
        docker, "docker_endpoint", lambda value: docker_endpoint(value, windows=True)
    )
    backend = DockerCLIBackend("python:3.11-slim", executable=sys.executable)
    assert backend.environment["DOCKER_HOST"] == "npipe:////./pipe/docker_engine"
    assert backend.environment["USERPROFILE"] == str(Path.home())
    with pytest.raises(ValueError):
        DockerCLIBackend(
            "python:3.11-slim",
            executable=sys.executable,
            client_environment={"DOCKER_CONTEXT": "x"},
        )


async def test_docker_cleanup_drains_noisy_client(tmp_path, monkeypatch):
    backend = DockerCLIBackend("python:3.11-slim", executable=sys.executable)
    commands = []

    async def noisy_client(command, *, cwd, env):
        commands.append(command)
        return await spawn_process_tree(
            [sys.executable, "-c", "import sys; sys.stdout.write('x'*500000)"],
            cwd=str(tmp_path),
            env=env,
            output_limit=1024,
        )

    monkeypatch.setattr(docker, "spawn_process_tree", noisy_client)
    async with asyncio.timeout(3):
        await backend._cleanup("orbit-test")
    assert commands == [[sys.executable, "rm", "--force", "orbit-test"]]
