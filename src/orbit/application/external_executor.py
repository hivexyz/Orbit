"""通过 Claude Code 的非交互入口执行外部角色任务。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from orbit.domain.orchestration import (
    ExecutionProgress,
    ExecutionRequest,
    ProgressCallback,
    ResultArtifact,
    render_execution_prompt,
)

log = logging.getLogger(__name__)


class ExecutionCancelled(asyncio.CancelledError):
    """服务端已取消/结束该任务；用于中止远端 worker 持有的本地引擎进程。"""


@dataclass(frozen=True)
class ExternalExecutionResult:
    ok: bool
    output: str = ""
    error: str | None = None


def _result_payload(stdout: str) -> dict[str, Any] | None:
    """Claude Code --output-format json 返回一个 result 对象，也容忍前后混入提示行。"""
    text = stdout.strip()
    if not text:
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        value = None
    if isinstance(value, dict):
        return value
    for line in reversed(text.splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and candidate.get("type") == "result":
            return candidate
    return None


def _clip(value: str, limit: int = 50000) -> str:
    return value if len(value) <= limit else value[:limit] + "\n…（内容过长，已截断）"


def resolve_workdir(value: str | None) -> str | None:
    """把用户填写的 Claude Code 工作目录规范化为存在的绝对路径。"""
    if value is None or not value.strip():
        return None
    directory = Path(value).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError("Claude Code 工作目录不存在")
    return str(directory)


def _progress_events(payload: dict[str, Any]) -> list[ExecutionProgress]:
    """把 stream-json 的单条消息压成可展示的进度摘要，不保存思考原文。"""
    kind = payload.get("type")
    session = payload.get("session_id")
    session_id = session if isinstance(session, str) else None
    if kind == "system" and payload.get("subtype") == "init":
        return [
            ExecutionProgress(phase="running", message="Claude Code 已启动", session_id=session_id)
        ]
    if kind == "result":
        ok = not payload.get("is_error")
        return [
            ExecutionProgress(
                phase="completed" if ok else "failed",
                message="Claude Code 已完成" if ok else "Claude Code 执行失败",
                session_id=session_id,
            )
        ]
    if kind not in {"assistant", "user"}:
        return []
    message = payload.get("message")
    if not isinstance(message, dict):
        return []
    content = message.get("content")
    if not isinstance(content, list):
        return []
    events: list[ExecutionProgress] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if kind == "user" and block.get("type") == "tool_result":
            text = "工具返回结果"
        elif kind == "assistant" and block.get("type") == "tool_use":
            text = "调用工具：" + str(block.get("name") or "未知")
        elif kind == "assistant" and block.get("type") == "text":
            text = str(block.get("text") or "")
        elif kind == "assistant" and block.get("type") == "thinking":
            text = "思考中…"
        else:
            continue
        if text:
            events.append(
                ExecutionProgress(phase="running", message=_clip(text, 500), session_id=session_id)
            )
    return events


def _result_from_payload(
    payload: dict[str, Any], returncode: int, stderr: str
) -> ExternalExecutionResult:
    text = payload.get("result")
    output = _clip(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False))
    if payload.get("is_error") or returncode != 0:
        error = output or payload.get("subtype") or stderr or "Claude Code 执行失败"
        return ExternalExecutionResult(False, output=output, error=_clip(error))
    return ExternalExecutionResult(True, output=output)


class ClaudeCodeExecutor:
    """非交互调用本地 Claude Code；子进程的 Hook 仍会正常采集 trace。"""

    kind = "claude-code"
    web_tools = ("WebSearch", "WebFetch")

    def __init__(self, executable: str | None = None) -> None:
        self._configured = executable

    def executable(self) -> str | None:
        if self._configured:
            return self._configured
        if os.name == "nt":
            # npm 在 Windows 上同时生成无扩展名脚本和 claude.cmd，后者才能被直接执行。
            for name in ("claude.cmd", "claude.exe", "claude"):
                path = shutil.which(name)
                if path:
                    return path
            return None
        return shutil.which("claude")

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            if os.name == "nt":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            else:
                process.terminate()
            await asyncio.wait_for(process.wait(), timeout=5)
        except (OSError, TimeoutError, ProcessLookupError):
            try:
                process.kill()
            except ProcessLookupError:
                pass

    async def run(
        self,
        prompt: str,
        *,
        cwd: Path,
        allowed_tools: tuple[str, ...] = (),
        on_event: ProgressCallback | None = None,
        resume_session_id: str | None = None,
    ) -> ExternalExecutionResult:
        executable = self.executable()
        if executable is None:
            return ExternalExecutionResult(
                False, error="找不到 Claude Code 命令 claude，请确认已安装并在 PATH 中"
            )
        if not await asyncio.to_thread(cwd.is_dir):
            return ExternalExecutionResult(False, error=f"工作目录不存在：{cwd}")
        if on_event is not None:
            return await self._run_stream(
                executable, prompt, cwd, allowed_tools, on_event, resume_session_id
            )
        args = [
            executable,
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            "acceptEdits",
        ]
        if allowed_tools:
            args.extend(["--allowedTools", ",".join(allowed_tools)])
        if resume_session_id:
            args.extend(["--resume", resume_session_id])
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return ExternalExecutionResult(False, error=f"无法启动 Claude Code：{exc}")
        try:
            # 不要把多行任务放进 argv：Windows 的 claude.cmd 用 %* 转发参数，会在换行处截断。
            stdout_raw, stderr_raw = await process.communicate(prompt.encode("utf-8"))
        except asyncio.CancelledError:
            await self._terminate(process)
            raise
        stdout = stdout_raw.decode("utf-8", errors="replace")
        stderr = stderr_raw.decode("utf-8", errors="replace")
        payload = _result_payload(stdout)
        if payload is None:
            detail = _clip((stderr or stdout).strip())
            return ExternalExecutionResult(
                process.returncode == 0,
                output=_clip(stdout.strip()),
                error=None if process.returncode == 0 else detail or "Claude Code 未返回结果",
            )
        return _result_from_payload(payload, process.returncode or 0, stderr)

    async def _run_stream(
        self,
        executable: str,
        prompt: str,
        cwd: Path,
        allowed_tools: tuple[str, ...],
        on_event: ProgressCallback,
        resume_session_id: str | None = None,
    ) -> ExternalExecutionResult:
        args = [
            executable,
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--permission-mode",
            "acceptEdits",
        ]
        if allowed_tools:
            args.extend(["--allowedTools", ",".join(allowed_tools)])
        if resume_session_id:
            args.extend(["--resume", resume_session_id])
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return ExternalExecutionResult(False, error=f"无法启动 Claude Code：{exc}")
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stderr_reader = asyncio.create_task(process.stderr.read())
        result_payload: dict[str, Any] | None = None
        try:
            try:
                process.stdin.write(prompt.encode("utf-8"))
                await process.stdin.drain()
                process.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            async for raw in process.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                if payload.get("type") == "result":
                    result_payload = payload
                for progress in _progress_events(payload):
                    try:
                        await on_event(progress)
                    except Exception:
                        log.warning("记录外部执行进度失败", exc_info=True)
            returncode = await process.wait()
            stderr = (await stderr_reader).decode("utf-8", errors="replace")
        except asyncio.CancelledError:
            await self._terminate(process)
            await asyncio.gather(stderr_reader, return_exceptions=True)
            raise
        finally:
            if not stderr_reader.done():
                stderr_reader.cancel()
                await asyncio.gather(stderr_reader, return_exceptions=True)
        if result_payload is None:
            return ExternalExecutionResult(
                False, error=_clip(stderr.strip()) or "Claude Code 未返回结构化结果"
            )
        return _result_from_payload(result_payload, returncode, stderr)

    async def execute(
        self, request: ExecutionRequest, *, on_event: ProgressCallback | None = None
    ) -> ResultArtifact:
        """ExecutionBackend 端口实现：把引擎结果归一为结构化 ResultArtifact。"""
        result = await self.run(
            render_execution_prompt(request),
            cwd=Path(request.workdir),
            allowed_tools=tuple(request.allowed_tools),
            on_event=on_event,
            resume_session_id=request.resume_session_id,
        )
        if result.ok:
            return ResultArtifact(status="completed", summary=result.output)
        if result.output:
            return ResultArtifact(
                status="partial",
                summary=result.output,
                unresolved=[result.error or "Claude Code 执行失败"],
            )
        return ResultArtifact(status="failed", unresolved=[result.error or "Claude Code 执行失败"])
