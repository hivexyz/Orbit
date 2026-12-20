"""外部 Claude Code 执行器的结果解析与工作目录校验。"""

import json
from pathlib import Path

import pytest

from orbit.application.external_executor import (
    ClaudeCodeExecutor,
    ExternalExecutionResult,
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
