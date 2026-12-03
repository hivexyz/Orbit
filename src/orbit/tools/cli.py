"""受信任 CLI 的执行后端：固定 argv、最小环境、限量读取及进程组清理。"""

import asyncio
import contextlib
import json
import os
import signal
from pathlib import Path
from typing import Any

from orbit.domain.models import ToolResult
from orbit.tools.base import Tool


class OutputLimitExceeded(Exception):
    pass


class CLITool(Tool):
    def validate(self, payload: dict[str, Any]) -> list[str]:
        errors = super().validate(payload)
        if errors:
            return errors
        for name, value in payload.items():
            if isinstance(value, (dict, list)) or value is None:
                errors.append(f"CLI 参数 {name} 必须为非空标量")
                continue
            text = str(value)
            if any(char in text for char in ("\x00", "\n", "\r")):
                errors.append(f"CLI 参数 {name} 包含控制字符")
            # argv 不经过 shell；额外禁止选项形态，防止参数被目标程序解释为新选项。
            if text.startswith("-") and not isinstance(value, (int, float)):
                errors.append(f"CLI 参数 {name} 不能以选项前缀开头")
            if name in self.config.path_args:
                path = self._resolve_argument_path(text)
                allowed = any(path.is_relative_to(Path(root)) for root in self.config.allowed_paths)
                denied = any(path.is_relative_to(Path(root)) for root in self.config.denied_paths)
                if not allowed or denied:
                    errors.append(f"CLI 路径参数 {name} 超出允许范围")
        return errors

    def _resolve_argument_path(self, value: str) -> Path:
        return (Path(self.config.workdir or ".") / value).resolve()

    def _environment(self) -> dict[str, str]:
        # 不继承宿主的全部环境，尤其是代理配置、加载器变量及无关云凭据。
        env = {"PATH": os.defpath, "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}
        for key in self.config.env_allowlist + self.config.secret_env_keys:
            if key in os.environ:
                env[key] = os.environ[key]
        return env

    async def execute(self, payload: dict[str, Any]) -> ToolResult:
        arguments = []
        for name in self.config.arg_names:
            if name in payload:
                value = payload[name]
                arguments.append(
                    str(self._resolve_argument_path(str(value)))
                    if name in self.config.path_args
                    else str(value)
                )
        try:
            process = await asyncio.create_subprocess_exec(
                *self.config.command,
                *arguments,
                cwd=self.config.workdir,
                env=self._environment(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=min(self.config.output_max_bytes, 65536),
            )
        except OSError:
            return ToolResult.failure("CLI_START_FAILED", "工具进程无法启动")

        captured = 0

        async def read_limited(stream: asyncio.StreamReader | None) -> bytes:
            nonlocal captured
            assert stream is not None
            chunks: list[bytes] = []
            while chunk := await stream.read(4096):
                captured += len(chunk)
                if captured > self.config.output_max_bytes:
                    raise OutputLimitExceeded
                chunks.append(chunk)
            return b"".join(chunks)

        readers = [
            asyncio.create_task(read_limited(process.stdout)),
            asyncio.create_task(read_limited(process.stderr)),
        ]
        try:
            async with asyncio.timeout(self.config.timeout_seconds):
                stdout, stderr = await asyncio.gather(*readers)
                code = await process.wait()
            if code != 0:
                return ToolResult.failure(
                    "CLI_EXIT_ERROR",
                    stderr.decode("utf-8", "replace")[:2048] or f"工具退出码为 {code}",
                )
            text = stdout.decode("utf-8", "replace").strip()
            try:
                output = json.loads(text)
            except (json.JSONDecodeError, RecursionError):
                output = {"text": text}
            return ToolResult(ok=True, output=output)
        except TimeoutError:
            return ToolResult.failure("TOOL_TIMEOUT", "工具执行超时", retryable=True)
        except OutputLimitExceeded:
            return ToolResult.failure("OUTPUT_LIMIT", "工具输出超过配置上限")
        finally:
            # 连同派生子进程一起终止；取消和父进程提前退出也走同一清理路径。
            for reader in readers:
                reader.cancel()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()
            await asyncio.gather(*readers, return_exceptions=True)
