"""通过 Claude Code、TRAE CLI 与 Codex CLI 的非交互入口执行外部角色任务。"""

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
    """把用户填写的工作目录规范化为存在的绝对路径。"""
    if value is None or not value.strip():
        return None
    directory = Path(value).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError("工作目录不存在")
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


def _error_text(value: Any, fallback: str) -> str:
    """兼容不同引擎的 error 字段：字符串、对象或嵌套 message。"""
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, dict):
        for key in ("message", "detail", "error"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return fallback
    return str(value)


def _jsonl_progress_events(
    payload: dict[str, Any],
    session_id: str | None,
    label: str,
    ignore_error_prefixes: tuple[str, ...] = (),
) -> list[ExecutionProgress]:
    """把 Codex/TRAE CLI exec --json 的 JSONL 事件压成可展示的进度摘要。"""

    def ignored(message: str) -> bool:
        return any(message.startswith(prefix) for prefix in ignore_error_prefixes)

    kind = payload.get("type")
    if kind == "thread.started":
        return [
            ExecutionProgress(phase="running", message=f"{label} 已启动", session_id=session_id)
        ]
    if kind == "turn.started":
        return [
            ExecutionProgress(phase="running", message=f"{label} 正在执行", session_id=session_id)
        ]
    if kind == "turn.completed":
        return [
            ExecutionProgress(phase="completed", message=f"{label} 已完成", session_id=session_id)
        ]
    if kind == "turn.failed":
        return [
            ExecutionProgress(phase="failed", message=f"{label} 执行失败", session_id=session_id)
        ]
    if kind == "error":
        message = _error_text(payload.get("message") or payload.get("error"), f"{label} 提示")
        if ignored(message):
            return []
        return [
            ExecutionProgress(
                phase="running",
                message=_clip(f"{label} 提示：" + message, 500),
                session_id=session_id,
            )
        ]
    if kind not in {"item.started", "item.completed"}:
        return []
    item = payload.get("item")
    if not isinstance(item, dict):
        return []
    item_type = item.get("type")
    if item_type == "agent_message":
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            return [
                ExecutionProgress(
                    phase="running", message=_clip(text.strip(), 500), session_id=session_id
                )
            ]
    elif item_type == "reasoning":
        return [ExecutionProgress(phase="running", message="思考中…", session_id=session_id)]
    elif item_type == "command_execution":
        command = str(item.get("command") or "")
        if kind == "item.started":
            message = "执行命令：" + _clip(command, 200)
        else:
            message = f"命令完成（退出码 {item.get('exit_code')}）：" + _clip(command, 200)
        return [ExecutionProgress(phase="running", message=message, session_id=session_id)]
    elif item_type == "file_change":
        return [ExecutionProgress(phase="running", message="修改文件", session_id=session_id)]
    elif item_type == "mcp_tool_call":
        name = item.get("tool") or item.get("name") or "MCP"
        return [
            ExecutionProgress(phase="running", message=f"调用 MCP：{name}", session_id=session_id)
        ]
    elif item_type == "web_search":
        return [ExecutionProgress(phase="running", message="执行网页搜索", session_id=session_id)]
    elif item_type == "plan_update":
        return [ExecutionProgress(phase="running", message="更新执行计划", session_id=session_id)]
    elif item_type == "error":
        message = _error_text(item.get("message"), f"{label} 提示")
        if ignored(message):
            return []
        return [
            ExecutionProgress(
                phase="running",
                message=_clip(f"{label} 提示：" + message, 500),
                session_id=session_id,
            )
        ]
    return []


class _JsonlCliExecutor:
    """Codex 与 TRAE CLI 共用的 exec --json 子进程执行与 JSONL 解析。"""

    kind = ""
    web_tools: tuple[str, ...] = ()
    display_name = ""
    missing_command = ""
    _ignore_error_prefixes: tuple[str, ...] = ()

    def __init__(self, executable: str | None = None) -> None:
        self._configured = executable

    def _executable_names(self) -> tuple[str, ...]:
        raise NotImplementedError

    def _fallback_executable(self) -> str | None:
        return None

    def executable(self) -> str | None:
        if self._configured:
            return self._configured
        for name in self._executable_names():
            path = shutil.which(name)
            if path:
                return path
        return self._fallback_executable()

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

    def _command(
        self, executable: str, allowed_tools: tuple[str, ...], resume_session_id: str | None
    ) -> list[str]:
        raise NotImplementedError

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
            return ExternalExecutionResult(False, error=self.missing_command)
        if not await asyncio.to_thread(cwd.is_dir):
            return ExternalExecutionResult(False, error=f"工作目录不存在：{cwd}")
        args = self._command(executable, allowed_tools, resume_session_id)
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            return ExternalExecutionResult(False, error=f"无法启动 {self.display_name}：{exc}")
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stderr_reader = asyncio.create_task(process.stderr.read())
        session_id: str | None = resume_session_id
        last_message: str | None = None
        errors: list[str] = []
        turn_completed = False
        turn_failed: str | None = None
        saw_event = False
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
                saw_event = True
                kind = payload.get("type")
                if kind == "thread.started":
                    value = payload.get("thread_id")
                    if isinstance(value, str) and value:
                        session_id = value
                elif kind == "turn.completed":
                    turn_completed = True
                elif kind == "turn.failed":
                    detail = payload.get("message") or payload.get("error")
                    turn_failed = _error_text(detail, f"{self.display_name} 执行失败")
                elif kind == "error":
                    message = _error_text(
                        payload.get("message") or payload.get("error"),
                        f"{self.display_name} 提示",
                    )
                    if not message.startswith(self._ignore_error_prefixes):
                        errors.append(message)
                item = payload.get("item")
                if kind == "item.completed" and isinstance(item, dict):
                    item_type = item.get("type")
                    if item_type == "agent_message":
                        text = item.get("text")
                        if isinstance(text, str):
                            last_message = text
                    elif item_type == "error":
                        item_message = item.get("message")
                        if (
                            isinstance(item_message, str)
                            and item_message
                            and not item_message.startswith(self._ignore_error_prefixes)
                        ):
                            errors.append(item_message)
                if on_event is not None:
                    for progress in _jsonl_progress_events(
                        payload, session_id, self.display_name, self._ignore_error_prefixes
                    ):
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
        if turn_failed:
            return ExternalExecutionResult(
                False, output=_clip(last_message or ""), error=turn_failed
            )
        if returncode != 0:
            detail = stderr.strip() or (
                errors[-1] if errors else f"{self.display_name} 退出码 {returncode}"
            )
            return ExternalExecutionResult(
                False, output=_clip(last_message or ""), error=_clip(detail)
            )
        if not saw_event:
            return ExternalExecutionResult(False, error=f"{self.display_name} 未返回结构化结果")
        if not turn_completed and last_message is None:
            return ExternalExecutionResult(False, error=f"{self.display_name} 未返回完成结果")
        return ExternalExecutionResult(True, output=_clip(last_message or ""))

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
                unresolved=[result.error or f"{self.display_name} 执行失败"],
            )
        return ResultArtifact(
            status="failed", unresolved=[result.error or f"{self.display_name} 执行失败"]
        )


class TraeCliExecutor(_JsonlCliExecutor):
    """非交互调用本地 TRAE CLI（traecli / traex）；子进程 Hook 仍会采集 trace。"""

    kind = "trae-cli"
    web_tools = ("web_search",)
    display_name = "TRAE CLI"
    missing_command = "找不到 TRAE CLI 命令 traecli/traex，请确认已安装并在 PATH 中"

    def _executable_names(self) -> tuple[str, ...]:
        if os.name == "nt":
            return ("traecli.exe", "traex.exe", "traecli.cmd", "traex.cmd")
        return ("traecli", "traex")

    def _command(
        self, executable: str, allowed_tools: tuple[str, ...], resume_session_id: str | None
    ) -> list[str]:
        args = [executable]
        if "web_search" in allowed_tools:
            args.append("--search")
        # 非交互 worker 必须关闭人工审批；沙箱限制写入范围到当前工作目录。
        args.extend(
            [
                "-a",
                "never",
                "--sandbox",
                "workspace-write",
                "exec",
                "--json",
                "--skip-git-repo-check",
            ]
        )
        if resume_session_id:
            args.extend(["resume", resume_session_id, "-"])
        return args


class CodexExecutor(_JsonlCliExecutor):
    """非交互调用本地 Codex CLI；Hook 由接入组件写入，worker 自动信任后采集 trace。"""

    kind = "codex-cli"
    web_tools = ("web_search",)
    display_name = "Codex CLI"
    missing_command = "找不到 Codex CLI 命令 codex，请确认已安装并在 PATH 中"
    # Codex 每次执行都会输出这些诊断告警；它们不是任务失败，不进入进度和错误摘要。
    _ignore_error_prefixes = (
        "`--dangerously-bypass-hook-trust` is enabled.",
        "Under-development features enabled:",
    )

    def _executable_names(self) -> tuple[str, ...]:
        if os.name == "nt":
            return ("codex.cmd", "codex.exe", "codex")
        return ("codex",)

    def _fallback_executable(self) -> str | None:
        """兼容非登录进程 PATH 不含 npm-global 的常见安装位置。"""
        home = Path.home()
        if os.name == "nt":
            candidates = [
                home / "AppData" / "Roaming" / "npm" / "codex.cmd",
                home / "AppData" / "Roaming" / "npm" / "codex.exe",
            ]
        else:
            candidates = [
                home / ".npm-global" / "bin" / "codex",
                home / ".local" / "bin" / "codex",
                Path("/opt/homebrew/bin/codex"),
                Path("/usr/local/bin/codex"),
            ]
        for candidate in candidates:
            if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
                return str(candidate)
        return None

    def _command(
        self, executable: str, allowed_tools: tuple[str, ...], resume_session_id: str | None
    ) -> list[str]:
        # -a never 与 --search 是 codex 顶层全局选项，必须放在 exec 子命令之前。
        args = [executable, "-a", "never"]
        if "web_search" in allowed_tools:
            args.append("--search")
        args.extend(
            [
                "exec",
                "--json",
                # 非交互 worker 不等待人工审批，沙箱限制写入范围到当前工作目录。
                "--sandbox",
                "workspace-write",
                "--skip-git-repo-check",
                # Orbit 组件刚写入并备份了 Hook；自动化 worker 显式跳过交互式哈希信任。
                "--dangerously-bypass-hook-trust",
            ]
        )
        if resume_session_id:
            args.extend(["resume", resume_session_id, "-"])
        return args
