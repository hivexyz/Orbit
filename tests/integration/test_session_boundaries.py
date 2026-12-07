"""通过真实文件与协议故障验证准入、预算、审批变更和后端失败边界。"""

import asyncio
import sys

import pytest

from orbit.config.models import RetryPolicy, ToolConfig
from orbit.domain.harness import AgentDefinition, Generation, HarnessError, TurnLimits, TurnStatus
from orbit.domain.models import Action, ModelUsage, Principal, ToolResult
from orbit.sdk import DockerCLIBackend, ExternalCLIBackend, Harness
from orbit.tools.cli import CLITool
from tests.integration.test_session_harness import (
    FileTool,
    ScriptedModel,
    create_session,
    final,
    make_harness,
    write,
)


async def test_write_metadata_cannot_bypass_effect_deduplication(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt")
    altered = write()
    altered.resolves = ["unrelated"]
    async with make_harness(
        settings, ScriptedModel([write(), altered], [final()]), tool
    ) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        await session.run("写入一次")
        assert tool.calls == 1 and tool.path.read_text(encoding="utf-8") == "一"
        assert any(
            item.result
            and item.result.error
            and item.result.error.code == "WRITE_ALREADY_ATTEMPTED"
            for item in (await session.state()).history
        )


async def test_failed_start_journal_prevents_external_effect(settings, tmp_path, monkeypatch):
    tool = FileTool(tmp_path / "effect.txt")
    async with make_harness(settings, ScriptedModel([write()]), tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        save = harness.store.save

        async def fail_start(record, kind, data, **kwargs):
            if kind == "tool_started":
                raise HarnessError("STORE_BLOCKED", "故障注入")
            return await save(record, kind, data, **kwargs)

        monkeypatch.setattr(harness.store, "save", fail_start)
        result = await session.run("写入")
        assert (
            result.turn.status == TurnStatus.FAILED and result.turn.stop_reason == "STORE_BLOCKED"
        )
        assert tool.calls == 0 and not tool.path.exists()


async def test_changed_tool_version_supersedes_old_approval(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt")
    async with make_harness(settings, ScriptedModel([write()], [final()]), tool) as harness:
        session = await create_session(harness, tools=["write_file"])
        waiting = await session.run("写入")
        old = waiting.interruptions[0]
        tool.config.version = "2"
        with pytest.raises(HarnessError, match="重新确认"):
            await harness.respond(
                session.id, "alice", waiting.turn.id, old.id, "old-reply", "allow_once"
            )
        state = await session.state()
        pending = [
            item for item in state.interactions if not item.obsolete and item.response is None
        ]
        assert len(pending) == 1 and pending[0].id != old.id
        assert state.interactions[0].obsolete and not tool.path.exists()
        await harness.respond(
            session.id, "alice", waiting.turn.id, pending[0].id, "new-reply", "allow_once"
        )
        assert (
            await harness.wait(session.id, "alice", waiting.turn.id)
        ).turn.status == TurnStatus.COMPLETED
        assert tool.calls == 1


async def test_pending_model_reservation_survives_restart(settings):
    class BlockedModel:
        def __init__(self):
            self.started = asyncio.Event()

        async def generate(self, request):
            self.started.set()
            await asyncio.Event().wait()

        async def close(self):
            pass

    model = BlockedModel()
    first = make_harness(settings, model)
    await first.start()
    session = await create_session(first)
    turn, _ = await first.submit(session.id, "alice", "等待模型", submission_id="submit-1")
    await asyncio.wait_for(model.started.wait(), 2)
    await first.stop()
    await first.stop()
    async with make_harness(settings, ScriptedModel()) as replacement:
        result = await replacement.store.get_turn(session.id, "alice", turn.id)
        assert result.status == TurnStatus.INTERRUPTED
        assert result.usage.model_calls == 1 and result.usage.estimated_calls == 1
        assert result.usage.output_tokens == 8192 and result.usage.reservation is None
        limits, family = await replacement.store.family_budget(
            await replacement.store.get(session.id, "alice")
        )
        assert family.output_tokens == 8192 and family.reserved_output_tokens == 0


async def test_active_deadline_records_unknown_write(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    async with make_harness(settings, ScriptedModel([write()]), tool) as harness:
        session = await create_session(
            harness, tools=["write_file"], approvals="never", limits=TurnLimits(timeout_seconds=0.1)
        )
        result = await session.run("写入")
        assert result.turn.status == TurnStatus.FAILED and result.turn.stop_reason == "time_limit"
        assert result.turn.usage.elapsed_seconds >= 0.1
        assert (await session.state()).history[-1].result.error.code == "TOOL_OUTCOME_UNKNOWN"
        assert tool.calls == 1


async def test_read_retries_use_fresh_arguments_and_account_attempts(settings):
    calls = []

    async def read(args, context):
        calls.append(dict(args))
        args.pop("value")
        if len(calls) == 1:
            return ToolResult.failure("TEMPORARY", "暂时不可用", retryable=True)
        return {"read": 7}

    model = ScriptedModel(
        [Action(kind="tool", name="read_value", arguments={"value": 7})], [final()]
    )
    async with Harness(settings, model=model) as harness:
        harness.register_tool(
            ToolConfig(
                name="read_value",
                kind="builtin",
                description="幂等读取",
                idempotent=True,
                retry=RetryPolicy(max_attempts=2, initial_delay_seconds=0.01),
                input_schema={
                    "type": "object",
                    "properties": {"value": {"type": "integer"}},
                    "required": ["value"],
                    "additionalProperties": False,
                },
            ),
            read,
        )
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(name="retry-reader", instructions="读取数据", tools=["read_value"]),
        )
        session = await agent.new_session()
        result = await session.run("读取")
        assert result.turn.status == TurnStatus.COMPLETED and result.turn.usage.tool_calls == 2
        assert calls == [{"value": 7}, {"value": 7}]
        assert len([item for item in (await session.state()).history if item.kind == "tool"]) == 1


async def test_invalid_model_json_does_not_stop_other_sessions(settings, tmp_path):
    model = ScriptedModel(
        [Action(kind="tool", name="write_file", arguments={"text": float("nan")})],
        [final("参数无效")],
    )
    tool = FileTool(tmp_path / "effect.txt")
    async with make_harness(settings, model, tool) as harness:
        session = await create_session(harness, tools=["write_file"], approvals="never")
        await session.run("处理无效参数")
        assert harness.ready and not tool.path.exists()
        assert any(item.text == "INVALID_ACTION_JSON" for item in (await session.state()).history)


async def test_external_cli_failure_never_runs_host_command(settings, tmp_path):
    target = tmp_path / "host-effect.txt"
    script = tmp_path / "write.py"
    script.write_text(
        "from pathlib import Path\nPath(" + repr(str(target)) + ").write_text('bad')\n",
        encoding="utf-8",
    )
    tool = CLITool(
        ToolConfig(
            name="external_write",
            kind="cli",
            description="外部写入",
            permission="writable",
            command=[sys.executable, str(script)],
            workdir=str(tmp_path),
        )
    )

    async def unavailable(tool, arguments, invocation):
        raise RuntimeError("外部执行器不可用")

    async with make_harness(
        settings, ScriptedModel([Action(kind="tool", name="external_write")], [final()]), tool
    ) as harness:
        harness.runtime.dispatcher.backend = ExternalCLIBackend(unavailable)
        session = await create_session(harness, tools=["external_write"], approvals="never")
        result = await session.run("执行")
        assert result.turn.status == TurnStatus.FAILED and not target.exists()


def test_docker_command_scopes_mounts_network_and_deadline(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    script = tmp_path / "read.py"
    script.write_text("print('ok')", encoding="utf-8")
    tool = CLITool(
        ToolConfig(
            name="read",
            kind="cli",
            description="容器读取",
            command=[sys.executable, str(script)],
            workdir=str(tmp_path),
            allowed_paths=[str(data)],
        )
    )
    backend = DockerCLIBackend("python:3.11-slim", executable=sys.executable)
    command = backend.command(tool, {}, "orbit-test", tmp_path / "env")
    assert "--read-only" in command and command[command.index("--network") + 1] == "none"
    assert "--pull=never" in command and "/usr/bin/timeout" in command
    assert any(str(data) in value and "readonly" in value for value in command)
    assert all("docker.sock" not in value for value in command)
    with pytest.raises(ValueError, match="本机"):
        DockerCLIBackend(
            "python:3.11-slim",
            executable=sys.executable,
            client_environment={"DOCKER_HOST": "tcp://remote:2375"},
        )


async def test_default_rule_mode_does_not_charge_a_model_request(settings):
    async with Harness(settings) as harness:
        agent = await harness.create_agent(
            Principal(name="alice"), AgentDefinition(name="no-model", instructions="回答")
        )
        session = await agent.new_session()
        result = await session.run("提问")
        assert result.turn.stop_reason == "MODEL_REQUIRED"
        assert result.turn.usage.model_calls == 0 and result.turn.usage.output_tokens == 0


async def test_agent_cannot_exceed_deployment_budget(settings):
    async with make_harness(settings, ScriptedModel()) as harness:
        with pytest.raises(HarnessError, match="部署方"):
            await harness.create_agent(
                Principal(name="alice"),
                AgentDefinition(
                    name="large", instructions="工作", limits=TurnLimits(max_model_calls=101)
                ),
            )


async def test_repeated_read_without_progress_stops_with_summary(settings, tmp_path):
    path = tmp_path / "constant.txt"
    path.write_text("不变的结果", encoding="utf-8")
    reads = []

    async def read(arguments, context):
        reads.append(path.read_text(encoding="utf-8"))
        return {"text": reads[-1]}

    class RepeatingModel:
        async def generate(self, request):
            return Generation(
                actions=[
                    final("无进展，停止重复读取")
                    if request.summary_only
                    else Action(kind="tool", name="read_constant")
                ],
                usage=ModelUsage(input_tokens=10, output_tokens=10),
            )

        async def close(self):
            pass

    async with Harness(settings, model=RepeatingModel()) as harness:
        harness.register_tool(
            ToolConfig(name="read_constant", kind="builtin", description="读取文件"), read
        )
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(name="repeating", instructions="读取", tools=["read_constant"]),
        )
        session = await agent.new_session()
        result = await session.run("读取文件")
        assert (
            result.turn.status == TurnStatus.FAILED
            and result.turn.stop_reason == "no_progress_limit"
        )
        assert len(reads) == 5 and result.turn.usage.summary_started


async def test_cancellation_during_begin_rolls_back_before_next_transaction(settings, monkeypatch):
    from orbit.security.redaction import Redactor
    from orbit.storage.sqlite import TaskStore

    store = TaskStore(settings.runtime, Redactor())
    await store.open()
    connection = store._connection
    execute = connection.execute
    started = asyncio.Event()

    async def begin_and_wait(sql, *args, **kwargs):
        result = await execute(sql, *args, **kwargs)
        if sql == "BEGIN IMMEDIATE":
            started.set()
            await asyncio.Event().wait()
        return result

    async def operation():
        async with store.transaction():
            raise AssertionError("取消应发生在进入事务体之前")

    try:
        monkeypatch.setattr(connection, "execute", begin_and_wait)
        active = asyncio.create_task(operation())
        await asyncio.wait_for(started.wait(), 2)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        monkeypatch.setattr(connection, "execute", execute)
        async with store.transaction() as current:
            assert (await (await current.execute("SELECT 1")).fetchone())[0] == 1
    finally:
        await store.close()


async def test_explicit_progress_polling_allows_repeated_result(settings):
    reads = []

    async def status(arguments, context):
        reads.append("running")
        return {"status": "running"}

    model = ScriptedModel(
        *[[Action(kind="tool", name="job_status")] for _ in range(7)], [final("检查完成")]
    )
    async with Harness(settings, model=model) as harness:
        harness.register_tool(
            ToolConfig(
                name="job_status",
                kind="builtin",
                description="查询后台任务",
                idempotent=True,
                allow_repeated_results=True,
            ),
            status,
        )
        agent = await harness.create_agent(
            Principal(name="alice"),
            AgentDefinition(name="polling", instructions="等待任务", tools=["job_status"]),
        )
        session = await agent.new_session()
        result = await session.run("查询进度")
        assert result.turn.status == TurnStatus.COMPLETED and len(reads) == 7
        assert result.turn.no_progress_calls == 0
