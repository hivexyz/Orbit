"""远端接入组件的任务 worker 契约：领取、回传、取消。"""

import asyncio
from types import SimpleNamespace

from orbit.domain.orchestration import (
    ExecutionProgress,
    ExecutionRequest,
    ResultArtifact,
    render_execution_prompt,
)
from orbit.installation.worker import ExecutionWorker


def _execution():
    request = ExecutionRequest(
        job_id="work-1",
        role="远端角色",
        description="在远端执行",
        instructions="只回复结果",
        task="做一件事",
        workdir=".",
    )
    return {
        "execution": {"job_id": "work-1", "lease_id": "lease-1", "request": request.model_dump()}
    }


class FakeClient:
    def __init__(self, execution=None, *, cancelled=False):
        self.execution = execution
        self.cancelled = cancelled
        self.progress = []
        self.heartbeats = []
        self.completed = []

    def claim_execution(self):
        return {"execution": self.execution}

    def heartbeat_execution(self, job_id, lease_id):
        self.heartbeats.append((job_id, lease_id))
        return {"accepted": True, "cancelled": self.cancelled}

    def report_execution_progress(self, job_id, lease_id, event):
        self.progress.append((job_id, lease_id, event))
        return {"accepted": True, "cancelled": self.cancelled}

    def complete_execution(self, job_id, lease_id, artifact, engine_session_id=None):
        self.completed.append((job_id, lease_id, artifact, engine_session_id))
        return {"ok": True}


class FakeExecutor:
    def __init__(self, cancelled=False):
        self.cancelled = cancelled
        self.requests = []

    async def execute(self, request, *, on_event=None):
        self.requests.append(request)
        await on_event(
            ExecutionProgress(phase="running", message="远端执行中", session_id="remote-session-1")
        )
        if self.cancelled:
            await on_event(ExecutionProgress(phase="failed", message="不应到达"))
        return ResultArtifact(status="completed", summary="远端结果")


def _worker(client, executor=None):
    component = SimpleNamespace(engine="claude-code", client=client)
    worker = ExecutionWorker(component)
    worker.executor = executor or FakeExecutor()
    return worker


def test_worker_claims_executes_and_completes_with_session_id():
    client = FakeClient(_execution()["execution"])
    worker = _worker(client)
    result = worker.run_once()
    assert result == {"job_id": "work-1", "status": "completed"}
    assert client.progress and client.progress[0][0:2] == ("work-1", "lease-1")
    assert client.progress[0][2]["session_id"] == "remote-session-1"
    assert client.completed
    (_, lease_id, artifact, session_id) = client.completed[0]
    assert lease_id == "lease-1" and session_id == "remote-session-1"
    assert artifact["status"] == "completed" and artifact["summary"] == "远端结果"
    assert render_execution_prompt(worker.executor.requests[0]).find("远端角色") >= 0


def test_worker_selects_engine_specific_executor():
    claude = ExecutionWorker(SimpleNamespace(engine="claude-code", client=FakeClient(None)))
    trae = ExecutionWorker(SimpleNamespace(engine="trae-cli", client=FakeClient(None)))
    codex = ExecutionWorker(SimpleNamespace(engine="codex-cli", client=FakeClient(None)))
    assert claude.executor is not None and claude.executor.kind == "claude-code"
    assert trae.executor is not None and trae.executor.kind == "trae-cli"
    assert codex.executor is not None and codex.executor.kind == "codex-cli"


def test_worker_reports_unsupported_engine():
    client = FakeClient(_execution()["execution"])
    worker = ExecutionWorker(SimpleNamespace(engine="unknown", client=client))
    result = worker.run_once()
    assert result == {"job_id": "work-1", "status": "failed"}
    artifact = client.completed[0][2]
    assert "尚不支持引擎" in artifact["unresolved"][0]


def test_worker_returns_idle_when_no_task():
    assert _worker(FakeClient(None)).run_once() is None


def test_worker_stops_locally_when_server_cancels_and_does_not_complete():
    client = FakeClient(_execution()["execution"], cancelled=True)
    worker = _worker(client)
    result = worker.run_once()
    assert result == {"job_id": "work-1", "status": "cancelled"}
    assert not client.completed


async def test_worker_sends_heartbeats_while_executor_runs():
    client = FakeClient(None)
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowExecutor:
        kind = "claude-code"
        web_tools = ()

        async def execute(self, request, *, on_event=None):
            started.set()
            await release.wait()
            return ResultArtifact(status="completed", summary="完成")

    worker = ExecutionWorker(
        SimpleNamespace(engine="claude-code", client=client),
        executor=SlowExecutor(),
        heartbeat_interval=0.01,
    )
    request = ExecutionRequest.model_validate(_execution()["execution"]["request"])
    task = asyncio.create_task(worker._execute("work-1", "lease-1", request))
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0.05)
    assert client.heartbeats
    release.set()
    artifact, _ = await task
    assert artifact.status == "completed"
