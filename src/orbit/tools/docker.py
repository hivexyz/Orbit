"""Docker CLI 隔离后端：固定程序映射、限量挂载和容器内超时，不回退到宿主。"""

import asyncio
import os
import re
import shutil
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from orbit.domain.models import ToolResult
from orbit.platform.docker import container_user, docker_endpoint
from orbit.platform.environment import child_environment, restrict_file
from orbit.platform.processes import finish_cleanup, spawn_process_tree
from orbit.tools.base import Tool
from orbit.tools.callback import ToolInvocation
from orbit.tools.cli import CLITool
from orbit.tools.execution import LocalExecutionBackend


class DockerClientTool(CLITool):
    def __init__(
        self, tool: Tool, command: list[str], directory: str, environment: dict[str, str]
    ) -> None:
        config = tool.config.model_copy(
            update={
                "command": command,
                "workdir": directory,
                "arg_names": [],
                "path_args": [],
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                "allowed_paths": [],
                "denied_paths": [],
                "retry": tool.config.retry.model_copy(update={"max_attempts": 1}),
            }
        )
        super().__init__(config)
        self.environment = environment

    def _environment(self) -> dict[str, str]:
        return self.environment


class DockerCLIBackend:
    def __init__(
        self,
        image: str,
        *,
        executable: str | None = None,
        programs: dict[str, str] | None = None,
        client_environment: dict[str, str] | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,255}", image):
            raise ValueError("容器镜像名称无效")
        self.executable = executable or shutil.which("docker") or ""
        if (
            not self.executable
            or not Path(self.executable).is_absolute()
            or not os.access(self.executable, os.X_OK)
        ):
            raise ValueError("Docker 可执行文件不可用")
        self.image = image
        self.programs = programs or {sys.executable: "/usr/local/bin/python"}
        self.environment = {
            **child_environment(),
            "HOME": str(Path.home()),
            **(client_environment or {}),
        }
        if os.name == "nt":
            self.environment.setdefault("USERPROFILE", str(Path.home()))
        if "DOCKER_CONTEXT" in self.environment:
            raise ValueError("挂载后端必须显式使用本机 Docker socket")
        self.environment["DOCKER_HOST"] = docker_endpoint(self.environment.get("DOCKER_HOST"))
        self.host = LocalExecutionBackend()

    def capabilities(self) -> dict[str, str]:
        return {
            "cli": "docker",
            "isolation": "container",
            "cli_network": "none",
            "callbacks": "host",
            "image": self.image,
        }

    def command(
        self, tool: Tool, arguments: dict[str, Any], name: str, env_file: Path
    ) -> list[str]:
        program = self.programs.get(tool.config.command[0])
        if not program or not PurePosixPath(program).is_absolute():
            raise ValueError("CLI 程序没有部署方配置的容器映射")
        flags = [
            self.executable,
            "run",
            "--name",
            name,
            "--rm",
            "--pull=never",
            "--read-only",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "128",
            "--memory",
            "512m",
            "--cpus",
            "1",
            "--user",
            container_user(),
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,size=16m",
            "--workdir",
            "/tmp",
            "--env-file",
            str(env_file),
        ]
        roots: list[tuple[Path, str]] = []
        for index, value in enumerate(tool.config.allowed_paths):
            root = Path(value).resolve()
            if (
                root != Path(os.path.abspath(value))
                or any(char in str(root) for char in (",", "\n", "\r"))
                or env_file.is_relative_to(root)
            ):
                raise ValueError("挂载不能使用符号链接、特殊分隔符或包含内部工作目录")
            if root.parent == root or not (root.is_file() or root.is_dir()):
                raise ValueError("挂载只允许指定的普通文件或目录")
            if any(
                Path(denied).resolve().is_relative_to(root) for denied in tool.config.denied_paths
            ):
                raise ValueError("允许挂载范围包含禁止路径，请缩小挂载范围")
            destination = f"/orbit/data/{index}"
            readonly = ",readonly" if tool.config.permission == "readonly" else ""
            flags += ["--mount", f"type=bind,src={root},dst={destination}{readonly}"]
            roots.append((root, destination))
        command = [program]
        for index, value in enumerate(tool.config.command[1:]):
            path = (Path(tool.config.workdir or ".") / value).resolve()
            if not value.startswith("-") and path.is_file():
                declared = Path(os.path.abspath(Path(tool.config.workdir or ".") / value))
                if declared != path or any(char in str(path) for char in (",", "\n", "\r")):
                    raise ValueError("程序文件不能使用符号链接或挂载分隔符")
                destination = f"/orbit/programs/{index}/{path.name}"
                flags += ["--mount", f"type=bind,src={path},dst={destination},readonly"]
                command.append(destination)
            else:
                command.append(value)
        for key in tool.config.arg_names:
            value = str(arguments[key])
            if key in tool.config.path_args:
                path = (Path(tool.config.workdir or ".") / value).resolve()
                match = next(
                    (
                        (root, destination)
                        for root, destination in roots
                        if path.is_relative_to(root)
                    ),
                    None,
                )
                if match is None:
                    raise ValueError("路径参数没有对应的授权挂载")
                value = str(PurePosixPath(match[1]) / path.relative_to(match[0]).as_posix())
            command.append(value)
        # 容器自身实施硬超时，宿主进程崩溃也不能使工具无限运行；镜像需包含 coreutils。
        return flags + [
            self.image,
            "/usr/bin/timeout",
            "--signal=TERM",
            "--kill-after=1s",
            f"{tool.config.timeout_seconds}s",
            *command,
        ]

    async def execute(
        self,
        tool: Tool,
        arguments: dict[str, Any],
        invocation: ToolInvocation | None,
    ) -> ToolResult:
        if tool.config.kind != "cli":
            return await self.host.execute(tool, arguments, invocation)
        if tool.validate(arguments):
            return ToolResult.failure("INVALID_ARGUMENTS", "容器工具参数不符合约束")
        name = "orbit-tool-" + uuid4().hex
        with TemporaryDirectory(prefix="orbit-docker-") as directory:
            env_file = Path(directory) / "environment"
            values = []
            for key in tool.config.env_allowlist + tool.config.secret_env_keys:
                if key not in os.environ:
                    continue
                value = os.environ[key]
                if (
                    not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                    or "\n" in value
                    or "\r" in value
                ):
                    return ToolResult.failure("SANDBOX_ENV_INVALID", "环境变量无法安全写入容器配置")
                values.append(f"{key}={value}")
            env_file.write_text("\n".join(values), encoding="utf-8")
            restrict_file(env_file)
            try:
                command = self.command(tool, arguments, name, env_file)
            except (ValueError, KeyError):
                return ToolResult.failure("SANDBOX_SCOPE_INVALID", "容器程序或挂载配置不符合约束")
            if invocation:
                await invocation.progress(
                    "容器执行环境已分配", {"backend": "docker", "container": name}
                )
            try:
                return await DockerClientTool(tool, command, directory, self.environment).execute(
                    {}
                )
            finally:
                await self._cleanup(name)

    async def _cleanup(self, name: str) -> None:
        tree = await spawn_process_tree(
            [self.executable, "rm", "--force", name], cwd=None, env=self.environment
        )
        try:
            async with asyncio.timeout(5):
                await tree.wait_discard_output()
        except TimeoutError:
            pass
        finally:
            await finish_cleanup(tree)
