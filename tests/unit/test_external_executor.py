"""外部执行器（Claude Code、TRAE CLI、Codex CLI）的结果解析与工作目录校验。"""

import json
import os
from pathlib import Path

import pytest

from orbit.application.external_executor import (
    ClaudeCodeExecutor,
    CodexExecutor,
    ExternalExecutionResult,
    TraeCliExecutor,
    _result_payload,
    resolve_workdir,
)
from orbit.domain.orchestration import ExecutionRequest, render_execution_prompt


def test_result_payload_accepts_plain_json_and_noisy_stdout():
    assert _result_payload('{"type":"result","result":"完成","is_error":false}') == {
        "type": "result",
        "result": "完成",
        "is_error": False,
    }
    noisy = 'warning line\n{"type":"result","result":"完成","is_error":false}\n'
    assert _result_payload(noisy)["result"] == "完成"
    assert _result_payload("not json") is None


def test_resolve_workdir_requires_existing_directory(tmp_path: Path):
    assert resolve_workdir(None) is None
    assert resolve_workdir("  ") is None
    assert resolve_workdir(str(tmp_path)) == str(tmp_path.resolve())
    with pytest.raises(ValueError, match="工作目录不存在"):
        resolve_workdir(str(tmp_path / "missing"))


async def test_executor_passes_multiline_prompt_via_stdin(monkeypatch, tmp_path: Path):
    captured = {}

    class FakeProcess:
        returncode = 0

        async def communicate(self, data):
            captured["input"] = data
            return b'{"type":"result","result":"OK1","is_error":false}', b""

    async def fake_create(*args, **kwargs):
        captured["args"] = args
        captured["stdin"] = kwargs.get("stdin")
        return FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    prompt = "你是外部角色「win-claude」。\n角色职责：测试。\n\n具体任务：只回复 OK1。"
    result = await ClaudeCodeExecutor("claude.cmd").run(
        prompt, cwd=tmp_path, allowed_tools=("WebSearch", "WebFetch")
    )
    assert result.ok and result.output == "OK1"
    assert captured["stdin"] is not None
    assert captured["input"] == prompt.encode("utf-8")
    assert prompt not in " ".join(str(arg) for arg in captured["args"])
    assert "--allowedTools" in captured["args"]
    assert "WebSearch,WebFetch" in captured["args"]


async def test_executor_backend_port_returns_structured_artifact(tmp_path: Path):
    executor = ClaudeCodeExecutor("claude.cmd")
    captured = {}

    async def fake_run(prompt, *, cwd, allowed_tools=(), on_event=None, resume_session_id=None):
        captured.update(
            prompt=prompt,
            cwd=cwd,
            allowed_tools=allowed_tools,
            resume_session_id=resume_session_id,
        )
        return ExternalExecutionResult(True, output="结构化结果")

    executor.run = fake_run  # type: ignore[method-assign]
    request = ExecutionRequest(
        job_id="work-test",
        role="调研人员",
        description="核实来源",
        instructions="只根据证据回答",
        task="核实这个项目",
        context={"parent_task": "调研"},
        workdir=str(tmp_path),
        allowed_tools=["WebSearch", "WebFetch"],
        resume_session_id="resume-session-1",
    )
    artifact = await executor.execute(request)
    assert artifact.status == "completed" and artifact.summary == "结构化结果"
    assert executor.kind == "claude-code"
    assert captured["cwd"] == tmp_path
    assert captured["allowed_tools"] == ("WebSearch", "WebFetch")
    assert "调研人员" in captured["prompt"] and "核实这个项目" in captured["prompt"]
    assert captured["prompt"] == render_execution_prompt(request)
    assert captured["resume_session_id"] == "resume-session-1"


async def test_executor_streams_progress_and_keeps_final_result(monkeypatch, tmp_path: Path):
    class FakeStdin:
        def __init__(self):
            self.data = b""

        def write(self, data):
            self.data += data

        async def drain(self):
            pass

        def close(self):
            pass

    class FakeStdout:
        def __init__(self, lines):
            self._lines = iter(lines)

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._lines)
            except StopIteration:
                raise StopAsyncIteration from None

    class FakeStderr:
        async def read(self):
            return b""

    class FakeProcess:
        def __init__(self):
            self.stdin = FakeStdin()
            self.returncode = None
            lines = [
                {"type": "system", "subtype": "init", "session_id": "engine-sess"},
                {
                    "type": "assistant",
                    "session_id": "engine-sess",
                    "message": {"content": [{"type": "text", "text": "先读取文件"}]},
                },
                {
                    "type": "assistant",
                    "session_id": "engine-sess",
                    "message": {"content": [{"type": "tool_use", "name": "Read", "input": {}}]},
                },
                {
                    "type": "result",
                    "is_error": False,
                    "result": "最终答案",
                    "session_id": "engine-sess",
                },
            ]
            self.stdout = FakeStdout([(json.dumps(line) + "\n").encode("utf-8") for line in lines])
            self.stderr = FakeStderr()

        async def wait(self):
            self.returncode = 0
            return 0

    captured = {}

    async def fake_create(*args, **kwargs):
        captured["args"] = args
        return FakeProcess()

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    events = []

    async def on_event(event):
        events.append(event)

    executor = ClaudeCodeExecutor("claude.cmd")
    result = await executor.run(
        "完整多行任务\n第二行",
        cwd=tmp_path,
        allowed_tools=("WebSearch",),
        on_event=on_event,
        resume_session_id="prev-session-1",
    )
    assert result.ok and result.output == "最终答案"
    assert "--verbose" in captured["args"]
    assert "stream-json" in captured["args"]
    assert "--resume" in captured["args"]
    assert captured["args"][captured["args"].index("--resume") + 1] == "prev-session-1"
    assert ["running", "running", "running", "completed"] == [e.phase for e in events]
    assert events[0].message == "Claude Code 已启动"
    assert events[1].message == "先读取文件"
    assert "Read" in events[2].message
    assert events[0].session_id == "engine-sess"


class _TraeFakeStdin:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        pass


class _TraeFakeStdout:
    def __init__(self, lines):
        self._lines = iter(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._lines)
        except StopIteration:
            raise StopAsyncIteration from None


class _TraeFakeStderr:
    async def read(self):
        return b""


class _TraeFakeProcess:
    def __init__(self, lines, returncode=0):
        self.stdin = _TraeFakeStdin()
        self.stdout = _TraeFakeStdout([(json.dumps(line) + "\n").encode("utf-8") for line in lines])
        self.stderr = _TraeFakeStderr()
        self.returncode = None
        self._returncode = returncode

    async def wait(self):
        self.returncode = self._returncode
        return self._returncode


async def test_trae_executor_parses_jsonl_events_and_passes_prompt_via_stdin(
    monkeypatch, tmp_path: Path
):
    captured = {}
    lines = [
        {"type": "thread.started", "thread_id": "trae-sess-1"},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "error", "message": "插件仓库不可访问"},
        },
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "uname -s",
                "aggregated_output": "Darwin\n",
                "exit_code": 0,
                "status": "completed",
            },
        },
        {
            "type": "item.completed",
            "item": {"id": "item_2", "type": "agent_message", "text": "Darwin"},
        },
        {"type": "turn.completed", "usage": {}},
    ]

    async def fake_create(*args, **kwargs):
        captured["args"] = args
        captured["process"] = _TraeFakeProcess(lines)
        return captured["process"]

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    events = []

    async def on_event(event):
        events.append(event)

    executor = TraeCliExecutor("traecli")
    result = await executor.run(
        "第一行任务\n第二行任务",
        cwd=tmp_path,
        allowed_tools=("web_search",),
        on_event=on_event,
    )
    assert result.ok and result.output == "Darwin"
    assert captured["process"].stdin.data == "第一行任务\n第二行任务".encode()
    args = captured["args"]
    assert args[0] == "traecli"
    assert "--search" in args
    assert "-a" in args and args[args.index("-a") + 1] == "never"
    assert "--sandbox" in args and args[args.index("--sandbox") + 1] == "workspace-write"
    assert "exec" in args and "--json" in args and "--skip-git-repo-check" in args
    assert "第一行任务" not in " ".join(str(item) for item in args)
    assert events[0].session_id == "trae-sess-1"
    assert events[0].message == "TRAE CLI 已启动"
    assert any("uname -s" in event.message for event in events)
    assert any(event.message == "Darwin" for event in events)
    assert events[-1].phase == "completed"


async def test_trae_executor_resume_command_and_failure_events(monkeypatch, tmp_path: Path):
    executor = TraeCliExecutor("traecli")
    args = executor._command("traecli", (), "thread-123")
    assert args[-3:] == ["resume", "thread-123", "-"]
    assert "--search" not in args
    lines = [
        {"type": "thread.started", "thread_id": "trae-sess-2"},
        {"type": "turn.started"},
        {"type": "turn.failed", "message": "模型调用失败"},
    ]

    async def fake_create(*args, **kwargs):
        return _TraeFakeProcess(lines)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    result = await executor.run("任务", cwd=tmp_path)
    assert not result.ok
    assert result.error == "模型调用失败"


async def test_codex_executor_parses_jsonl_events_and_passes_prompt_via_stdin(
    monkeypatch, tmp_path: Path
):
    captured = {}
    lines = [
        {"type": "thread.started", "thread_id": "codex-sess-1"},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {
                "id": "item_1",
                "type": "command_execution",
                "command": "pwd",
                "aggregated_output": str(tmp_path),
                "exit_code": 0,
                "status": "completed",
            },
        },
        {
            "type": "item.completed",
            "item": {"id": "item_2", "type": "agent_message", "text": "Codex 结果"},
        },
        {"type": "turn.completed", "usage": {"output_tokens": 12}},
    ]

    async def fake_create(*args, **kwargs):
        captured["args"] = args
        captured["process"] = _TraeFakeProcess(lines)
        return captured["process"]

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    events = []

    async def on_event(event):
        events.append(event)

    executor = CodexExecutor("codex")
    result = await executor.run(
        "第一行任务\n第二行任务",
        cwd=tmp_path,
        allowed_tools=("web_search",),
        on_event=on_event,
    )
    assert result.ok and result.output == "Codex 结果"
    assert captured["process"].stdin.data == "第一行任务\n第二行任务".encode()
    args = captured["args"]
    assert args[0] == "codex"
    assert args[1:5] == ("-a", "never", "--search", "exec")
    assert "--json" in args
    assert args[args.index("--sandbox") + 1] == "workspace-write"
    assert "--approve-for-me" not in args
    assert "--skip-git-repo-check" in args
    assert "--dangerously-bypass-hook-trust" in args
    assert "第一行任务" not in " ".join(str(item) for item in args)
    assert events[0].session_id == "codex-sess-1"
    assert events[0].message == "Codex CLI 已启动"
    assert any("pwd" in event.message for event in events)
    assert any(event.message == "Codex 结果" for event in events)
    assert events[-1].phase == "completed"


async def test_codex_executor_resume_command_and_failure_events(monkeypatch, tmp_path: Path):
    executor = CodexExecutor("codex")
    args = executor._command("codex", (), "thread-123")
    assert args[-3:] == ["resume", "thread-123", "-"]
    assert "--search" not in args
    lines = [
        {"type": "thread.started", "thread_id": "codex-sess-2"},
        {"type": "turn.started"},
        {"type": "error", "message": "reconnecting"},
        {"type": "turn.failed", "error": {"message": "模型调用失败"}},
    ]

    async def fake_create(*args, **kwargs):
        return _TraeFakeProcess(lines)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    events = []

    async def on_event(event):
        events.append(event)

    result = await executor.run("任务", cwd=tmp_path, on_event=on_event)
    assert not result.ok
    assert result.error == "模型调用失败"
    assert any("Codex CLI 提示：reconnecting" in event.message for event in events)


async def test_codex_executor_transient_error_does_not_fail_completed_turn(
    monkeypatch, tmp_path: Path
):
    lines = [
        {"type": "thread.started", "thread_id": "codex-sess-3"},
        {"type": "turn.started"},
        {"type": "error", "message": "临时重连"},
        {
            "type": "item.completed",
            "item": {
                "id": "item_w",
                "type": "error",
                "message": (
                    "`--dangerously-bypass-hook-trust` is enabled. "
                    "Enabled hooks may run without review."
                ),
            },
        },
        {
            "type": "item.completed",
            "item": {"id": "item_0", "type": "agent_message", "text": "仍然完成"},
        },
        {"type": "turn.completed"},
    ]

    async def fake_create(*args, **kwargs):
        return _TraeFakeProcess(lines)

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create)
    events = []

    async def on_event(event):
        events.append(event)

    result = await CodexExecutor("codex").run("任务", cwd=tmp_path, on_event=on_event)
    assert result.ok and result.output == "仍然完成"
    assert not any("dangerously-bypass-hook-trust" in event.message for event in events)


@pytest.mark.skipif(os.name == "nt", reason="POSIX 可执行位与 ~/.npm-global 布局")
def test_codex_executor_finds_npm_global_fallback(monkeypatch, tmp_path: Path):
    executable = tmp_path / ".npm-global" / "bin" / "codex"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert CodexExecutor().executable() == str(executable)
