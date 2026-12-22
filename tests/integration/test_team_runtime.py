"""异步员工真实运行：任务隔离、结果续接、撤销和服务恢复。"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from orbit.application.factory import build_tools
from orbit.application.team_service import TeamService
from orbit.config.models import CredentialConfig
from orbit.domain.harness import Generation
from orbit.domain.models import Action, ModelUsage
from orbit.domain.orchestration import (
    ExecutionProgress,
    ExecutionRequest,
    RemoteCompletionReport,
    RemoteHeartbeat,
    RemoteProgressReport,
    ResultArtifact,
    render_execution_prompt,
)
from orbit.domain.team import (
    EmployeeConfig,
    McpRegistration,
    McpToolPolicy,
    TeamError,
    TeamJob,
    TeamSubmission,
)
from orbit.entrypoints.api import create_app
from orbit.security.auth import Authenticator
from orbit.security.redaction import Redactor
from tests.integration.test_mcp_tool import mcp_url as mcp_url
from tests.integration.test_session_harness import FileTool


class TeamModel:
    def __init__(self):
        self.employee_id = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        personal = "个人助手" in request.instructions
        if request.text == "另一个请求":
            action = Action(kind="final", answer="新的对话已处理")
        elif request.text.startswith("员工任务已返回"):
            action = Action(kind="final", answer="已整合员工结果：" + str(request.inputs["output"]))
        elif personal:
            has_receipt = any(
                item.get("action", {}).get("name") == "delegate_employee"
                for item in request.history
                if isinstance(item.get("action"), dict)
            )
            action = (
                Action(kind="final", answer="任务已安排，正在后台执行")
                if has_receipt
                else Action(
                    kind="tool",
                    name="delegate_employee",
                    arguments={"employee_id": self.employee_id, "text": "完成需求文档"},
                )
            )
        else:
            self.started.set()
            await self.release.wait()
            action = Action(kind="final", answer="需求文档已完成")
        return Generation(actions=[action], usage=ModelUsage(input_tokens=10, output_tokens=10))

    async def close(self):
        pass


async def wait_status(service, job_id, expected, wait_seconds=5):
    async with asyncio.timeout(wait_seconds):
        while True:
            job = await service.store.job("local", job_id)
            if job.status in expected:
                return job
            await asyncio.sleep(0.02)


async def claim_external(service, installation, wait_seconds=5):
    async with asyncio.timeout(wait_seconds):
        while True:
            claim = await service.claim_external_execution(installation)
            if claim is not None:
                return claim
            await asyncio.sleep(0.02)


async def make_service(settings, model):
    service = TeamService(
        settings, Authenticator(settings.auth), build_tools(settings), Redactor(), model
    )
    await service.start()
    await service.bootstrap("local")
    agents = await service.store.assets("local", "agent")
    model.employee_id = next(a.id for a in agents if a.data["name"] == "产品经理")
    return service


async def test_async_employee_does_not_block_conversation_and_result_resumes_parent(settings):
    settings.runtime.concurrency = 2
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit("local", TeamSubmission(text="写需求", request_id="root"))
        await asyncio.wait_for(model.started.wait(), 3)
        other = await service.submit("local", TeamSubmission(text="另一个请求", request_id="other"))
        result = await wait_status(service, other.id, {"completed"})
        assert result.output == "新的对话已处理"
        assert not model.release.is_set()
        assert len(await service.store.jobs("local")) == 3
        model.release.set()
        finished = await wait_status(service, root.id, {"completed"})
        assert finished.output == "已整合员工结果：需求文档已完成"
        assert finished.budget_started_at is not None
        assert finished.checkpoints[-1].phase == "aggregating"
        assert "产品经理" in finished.checkpoints[-1].message
        employee = next(j for j in await service.store.jobs("local") if j.parent_id == root.id)
        assert employee.status == "completed"
        assert employee.notified
        assert finished.session_id != employee.session_id != result.session_id
    finally:
        model.release.set()
        await service.stop()


async def test_bootstrap_can_skip_default_agents(settings):
    settings.team.seed_defaults = False
    model = TeamModel()
    service = TeamService(
        settings, Authenticator(settings.auth), build_tools(settings), Redactor(), model
    )
    await service.start()
    try:
        await service.bootstrap("local")
        assert await service.store.assets("local", "agent") == []
        await service.bootstrap("local")
        assert await service.store.assets("local", "agent") == []
    finally:
        await service.stop()


async def test_personal_agent_can_list_agents_without_requesting_permission(settings):
    service = await make_service(settings, TeamModel())
    try:
        personal = next(
            agent
            for agent in await service.store.assets("local", "agent")
            if agent.data["personal"]
        )
        job = TeamJob(
            owner="local",
            agent_id=personal.id,
            agent_revision=personal.revision,
            request_id="list-agents",
            text="当前有几个 Agent",
            snapshot={
                "agent": personal.model_dump(mode="json"),
                "skills": [],
                "mcp": [],
            },
        )
        service.by_session["session-list-agents"] = job
        session = SimpleNamespace(id="session-list-agents")
        definitions = {item["name"]: item for item in service.extensions.definitions(session)}
        assert "list_agents" in definitions
        assert service.extensions.permission("list_agents") == "readonly"
        result = await service.extensions.execute(
            session, Action(kind="tool", name="list_agents", arguments={}), "call-list-agents"
        )
        assert result.ok
        assert {item["name"] for item in result.output["agents"]} >= {
            "产品经理",
            "研发工程师",
            "个人助手",
        }
        assert all("tools" not in item for item in result.output["agents"])
    finally:
        await service.stop()


async def test_empty_employee_directory_and_skills_are_not_global(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit("local", TeamSubmission(text="写需求", request_id="isolation"))
        await asyncio.wait_for(model.started.wait(), 3)
        employee_request = next(r for r in model.requests if "个人助手" not in r.instructions)
        assert employee_request.catalog["skills"] == []
        tools = {item["name"] for item in employee_request.catalog["tools"]}
        assert "py_version" not in tools
        assert "metric_query" not in tools
        assert "delegate_employee" not in tools
        assert "request_assistance" in tools
        await service.cancel("local", root.id)
    finally:
        model.release.set()
        await service.stop()


async def test_cancel_root_stops_employee_and_ignores_late_result(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit("local", TeamSubmission(text="写需求", request_id="cancel"))
        await asyncio.wait_for(model.started.wait(), 3)
        await service.cancel("local", root.id)
        model.release.set()
        await asyncio.sleep(0.2)
        assert (await service.store.job("local", root.id)).status == "cancelled"
        children = [j for j in await service.store.jobs("local") if j.parent_id == root.id]
        assert len(children) == 1
        assert children[0].status == "cancelled"
    finally:
        await service.stop()


async def test_agent_disable_blocks_inflight_job(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        await service.submit("local", TeamSubmission(text="写需求", request_id="disable"))
        await asyncio.wait_for(model.started.wait(), 3)
        employee = await service.store.asset("local", "agent", model.employee_id)
        await service.assets.toggle("local", "agent", employee.id, employee.revision, False)
        await service.changed("local")
        child = next(j for j in await service.store.jobs("local") if j.agent_id == employee.id)
        blocked = await wait_status(service, child.id, {"waiting_permission"})
        assert blocked.permission_request["agent_id"] == employee.id
        assert blocked.permission_request["url"] == "/manage/agents?edit=" + employee.id
        assert blocked.output is None
    finally:
        model.release.set()
        await service.stop()


async def test_duplicate_root_request_does_not_dispatch_twice(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        first, second = await asyncio.gather(
            *[
                service.submit("local", TeamSubmission(text="写需求", request_id="duplicate"))
                for _ in range(2)
            ]
        )
        assert first.id == second.id
        await asyncio.wait_for(model.started.wait(), 3)
        assert len(await service.store.jobs("local")) == 2
    finally:
        model.release.set()
        await service.stop()


async def test_personal_followup_includes_previous_result_without_breaking_retry(settings):
    model = TeamModel()
    model.release.set()
    service = await make_service(settings, model)
    try:
        first = await service.submit(
            "local", TeamSubmission(text="写需求", request_id="context-one")
        )
        await wait_status(service, first.id, {"completed"})
        second_input = TeamSubmission(text="另一个请求", request_id="context-two")
        second = await service.submit("local", second_input)
        await wait_status(service, second.id, {"completed"})
        request = next(r for r in model.requests if r.text == "另一个请求")
        assert request.inputs["recent_conversations"] == [
            {
                "task_id": first.id,
                "request": "写需求",
                "status": "completed",
                "result": "已整合员工结果：需求文档已完成",
            }
        ]
        retried = await service.submit("local", second_input)
        assert retried.id == second.id
        assert len([j for j in await service.store.jobs("local") if j.kind == "conversation"]) == 2
    finally:
        await service.stop()


async def test_persisted_queue_is_recovered_after_coordinator_restart(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    # 模拟派单已落库、后台消费者尚未领取时退出，业务接收仍走同一个入口。
    service._closed = True
    service._wake.set()
    await service._loop_task
    queued = await service.submit(
        "local", TeamSubmission(text="写需求", request_id="queued-restart")
    )
    assert queued.session_id is None
    assert model.requests == []
    await service.stop()
    recovered_model = TeamModel()
    recovered_model.employee_id = model.employee_id
    recovered_model.release.set()
    restarted = TeamService(
        settings, Authenticator(settings.auth), build_tools(settings), Redactor(), recovered_model
    )
    await restarted.start()
    try:
        recovered = await wait_status(restarted, queued.id, {"completed"})
        assert recovered.output == "已整合员工结果：需求文档已完成"
        assert len(await restarted.store.jobs("local")) == 2
    finally:
        await restarted.stop()


async def test_new_employee_defaults_to_deployment_budget(settings):
    settings.runtime.harness_budget.max_model_calls = 12
    service = await make_service(settings, TeamModel())
    try:
        employee = await service.assets.save_employee(
            "local", EmployeeConfig(name="新员工", instructions="处理任务")
        )
        assert employee.data["limits"]["max_model_calls"] == 12
    finally:
        await service.stop()


async def test_employee_result_delivery_is_idempotent(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit(
            "local", TeamSubmission(text="写需求", request_id="result-once")
        )
        await asyncio.wait_for(model.started.wait(), 3)
        model.release.set()
        await wait_status(service, root.id, {"completed"})
        child = next(j for j in await service.store.jobs("local") if j.parent_id == root.id)
        for _ in range(3):
            await service._notify_parent(child)
        callbacks = [r for r in model.requests if r.text.startswith("员工任务已返回")]
        assert len(callbacks) == 1
        assert callbacks[0].inputs["task_id"] == child.id
    finally:
        await service.stop()


async def test_completed_results_survive_service_restart(settings):
    model = TeamModel()
    model.release.set()
    service = await make_service(settings, model)
    root = await service.submit("local", TeamSubmission(text="写需求", request_id="restart"))
    finished = await wait_status(service, root.id, {"completed"})
    await service.stop()
    fresh_model = TeamModel()
    restarted = await make_service(settings, fresh_model)
    try:
        restored = await restarted.detail("local", root.id)
        assert restored["output"] == "已整合员工结果：需求文档已完成"
        assert restored["session_id"] == finished.session_id
        assert fresh_model.requests == []
    finally:
        await restarted.stop()


class ToolModel(TeamModel):
    async def generate(self, request):
        self.requests.append(request)
        tools = [item["name"] for item in request.catalog["tools"]]
        results = [item["result"] for item in request.history if item.get("result")]
        if any(result.get("ok") for result in results):
            action = Action(kind="final", answer="已根据实际工具结果完成")
        elif any(name.startswith("mcp_") for name in tools):
            action = Action(
                kind="tool",
                name=next(n for n in tools if n.startswith("mcp_")),
                arguments={"a": 2, "b": 3},
            )
        elif "py_version" in tools:
            action = Action(kind="tool", name="py_version", arguments={})
        else:
            action = Action(
                kind="tool", name="request_capability", arguments={"reason": "需要读取版本"}
            )
        return Generation(actions=[action], usage=ModelUsage(input_tokens=10, output_tokens=10))


async def test_real_mcp_discovery_binding_and_execution(settings, mcp_url):
    model = ToolModel()
    service = await make_service(settings, model)
    try:
        connection = await service.assets.save_connection(
            "local", McpRegistration(name="计算服务", url=mcp_url)
        )
        discovered = await service.assets.discover_connection("local", connection.id)
        assert discovered.data["status"] == "ready"
        assert {t["name"] for t in discovered.data["tools"]} == {"add", "fail", "large", "huge"}
        await service.assets.confirm_tools(
            "local",
            connection.id,
            McpToolPolicy(revision=discovered.revision, permissions={"add": "readonly"}),
        )
        agent = await service.store.asset("local", "agent", model.employee_id)
        config = EmployeeConfig.model_validate(
            {**agent.data, "revision": agent.revision, "mcp": {connection.id: ["add"]}}
        )
        await service.assets.save_employee("local", config, agent.id)
        await service.changed("local")
        job = await service.submit(
            "local", TeamSubmission(text="计算2+3", request_id="real-mcp", agent_id=agent.id)
        )
        final = await wait_status(service, job.id, {"completed", "failed"})
        assert final.status == "completed"
        detail = await service.detail("local", job.id)
        outputs = [
            item["result"]["output"]
            for item in detail["history"]
            if item.get("result") and item["result"]["ok"]
        ]
        assert outputs == [{"total": 5}]
        exposed = [t for t in model.requests[0].catalog["tools"] if t["name"].startswith("mcp_")]
        assert len(exposed) == 1
    finally:
        await service.stop()


async def test_permission_request_parks_and_new_config_resumes_same_job(settings):
    model = ToolModel()
    service = await make_service(settings, model)
    try:
        job = await service.submit(
            "local",
            TeamSubmission(text="读取版本", request_id="permission", agent_id=model.employee_id),
        )
        blocked = await wait_status(service, job.id, {"waiting_permission"})
        assert len(model.requests) == 1
        agent = await service.store.asset("local", "agent", model.employee_id)
        await service.assets.save_employee(
            "local",
            EmployeeConfig.model_validate(
                {**agent.data, "revision": agent.revision, "tools": ["py_version"]}
            ),
            agent.id,
        )
        await service.changed("local")
        resumed = await service.resume("local", job.id)
        completed = await wait_status(service, job.id, {"completed"})
        assert completed.id == blocked.id == resumed.id
        assert completed.attempt == 2
        assert completed.session_id != blocked.session_id
        assert completed.output == "已根据实际工具结果完成"
        detail = await service.detail("local", job.id)
        assert detail["shared_usage"]["model_calls"] == 3
        print(
            "\nUT_ALLOCATION "
            + json.dumps(
                {
                    "id": "allocation-15",
                    "status": "not_applicable",
                    "source": "src/orbit/storage/sessions.py:SessionStore._accept_turn",
                    "reason": "新增轮次标识用于预算锚点，没有改变集合容量或预分配。",
                }
            )
        )
    finally:
        await service.stop()


async def test_dependency_waits_and_passes_prd_output_to_developer(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit(
            "local", TeamSubmission(text="写需求", request_id="dependencies")
        )
        await asyncio.wait_for(model.started.wait(), 3)
        pm = next(j for j in await service.store.jobs("local") if j.parent_id == root.id)
        dev = next(
            a
            for a in await service.store.assets("local", "agent")
            if a.data["name"] == "研发工程师"
        )
        parent = await service.store.job("local", root.id)
        child = await service.delegate(
            parent, dev.id, "根据需求实现", {}, "dependency-call", [pm.id]
        )
        assert child.status == "queued"
        await asyncio.sleep(0.1)
        assert not any("研发工程师" in r.instructions for r in model.requests)
        model.release.set()
        await wait_status(service, root.id, {"completed"})
        request = next(r for r in model.requests if "研发工程师" in r.instructions)
        assert request.inputs["dependency_results"] == [
            {"task_id": pm.id, "output": "需求文档已完成"}
        ]
    finally:
        model.release.set()
        await service.stop()


async def test_hidden_skill_cannot_be_loaded_by_guessing_name(settings):
    class HiddenSkillModel(TeamModel):
        async def generate(self, request):
            self.requests.append(request)
            return Generation(
                actions=[Action(kind="tool", name="load_skill", arguments={"name": "metric-brief"})]
            )

    model = HiddenSkillModel()
    service = await make_service(settings, model)
    try:
        job = await service.submit(
            "local",
            TeamSubmission(text="读取未授权Skill", request_id="hidden", agent_id=model.employee_id),
        )
        blocked = await wait_status(service, job.id, {"waiting_permission"})
        session = await service.harness.store.get(blocked.session_id, "local")
        assert session.loaded_skills == {}
        assert model.requests[0].catalog["skills"] == []
        assert len(model.requests) == 1
    finally:
        await service.stop()


class LoadingSkillModel(TeamModel):
    async def generate(self, request):
        self.requests.append(request)
        results = [item for item in request.history if item.get("result")]
        summary = next(
            (
                item["result"]["output"]
                for item in results
                if item.get("action", {}).get("name") == "metric_summary"
            ),
            None,
        )
        queried = next(
            (
                item["result"]["output"]
                for item in results
                if item.get("action", {}).get("name") == "run_skill_script"
            ),
            None,
        )
        loaded = next(
            (item.get("active_skills", []) for item in request.history if "active_skills" in item),
            [],
        )
        if summary:
            action = Action(kind="final", answer=json.dumps(summary, ensure_ascii=False))
        elif queried:
            action = Action(kind="tool", name="metric_summary", arguments={"rows": queried["rows"]})
        elif loaded:
            action = Action(
                kind="tool",
                name="run_skill_script",
                arguments={
                    "name": "metric-brief",
                    "path": "scripts/read_metrics.py",
                    "arguments": {"path": request.inputs["path"]},
                },
            )
        else:
            assert "active_skills" not in request.inputs
            assert [item["name"] for item in request.catalog["skills"]] == ["metric-brief"]
            action = Action(kind="tool", name="load_skill", arguments={"name": "metric-brief"})
        return Generation(actions=[action], usage=ModelUsage(input_tokens=10, output_tokens=10))


async def test_allowed_skill_loads_and_executes_with_isolated_task_inputs(settings):
    model = LoadingSkillModel()
    service = await make_service(settings, model)
    try:
        source = Path(__file__).parents[2] / "skills/metric-brief"
        skill = await service.assets.register_skill("local", str(source))
        employee = await service.store.asset("local", "agent", model.employee_id)
        await service.assets.save_employee(
            "local",
            EmployeeConfig.model_validate(
                {
                    **employee.data,
                    "revision": employee.revision,
                    "skills": [skill.id],
                    "tools": ["metric_query", "metric_summary"],
                }
            ),
            employee.id,
        )
        await service.changed("local")
        job = await service.submit(
            "local",
            TeamSubmission(
                text="读取指标并生成简报",
                request_id="isolated-skill",
                agent_id=employee.id,
                inputs={
                    "path": "examples/data/metrics.csv",
                    "active_skills": [],
                    "allowed_tools": ["untrusted"],
                    "catalog": {"skills": []},
                },
            ),
        )
        result = await wait_status(service, job.id, {"completed", "failed", "waiting_permission"})
        assert result.status == "completed"
        assert json.loads(result.output) == {"count": 3, "total": 162.0, "average": 54.0}
        first = model.requests[0]
        assert first.inputs == {"path": "examples/data/metrics.csv"}
        detail = await service.detail("local", job.id)
        assert [
            item["action"]["name"]
            for item in detail["history"]
            if item.get("action") and item.get("result")
        ] == [
            "load_skill",
            "run_skill_script",
            "metric_summary",
        ]
    finally:
        await service.stop()


async def test_delegation_does_not_propagate_parent_runtime_authority(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        parent = await service.submit(
            "local", TeamSubmission(text="写需求", request_id="authority")
        )
        await asyncio.wait_for(model.started.wait(), 3)
        parent = await service.store.job("local", parent.id)
        child = await service.delegate(
            parent,
            model.employee_id,
            "另一个独立子任务",
            {
                "active_skills": [],
                "disabled_skills": ["metric-brief"],
                "allowed_skills": ["private"],
                "principal": {"name": "admin"},
                "business_input": [1, 2, 3],
            },
            "reserved-arguments",
            [],
        )
        assert child.inputs == {"business_input": [1, 2, 3], "parent_task": "写需求"}
    finally:
        model.release.set()
        await service.stop()


async def test_agent_revoked_while_queued_never_starts_model(settings):
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        service._closed = True
        service._wake.set()
        await service._loop_task
        queued = await service.submit(
            "local",
            TeamSubmission(
                text="独立任务",
                request_id="queued-disabled",
                agent_id=model.employee_id,
            ),
        )
        employee = await service.store.asset("local", "agent", model.employee_id)
        await service.assets.toggle("local", "agent", employee.id, employee.revision, False)
        await service.changed("local")
        await service._advance(await service.store.job("local", queued.id))
        blocked = await service.store.job("local", queued.id)
        assert blocked.status == "waiting_permission"
        assert blocked.session_id is None
        assert model.requests == []
    finally:
        await service.stop()


async def test_permission_resume_requires_actual_change_and_original_deadline(settings):
    model = ToolModel()
    service = await make_service(settings, model)
    try:
        job = await service.submit(
            "local",
            TeamSubmission(text="查询版本", request_id="check-resume", agent_id=model.employee_id),
        )
        await wait_status(service, job.id, {"waiting_permission"})
        with pytest.raises(TeamError) as unchanged:
            await service.resume("local", job.id)
        assert unchanged.value.code == "AUTHORIZATION_UNCHANGED"
        current = await service.store.job("local", job.id)
        current.created_at = "2020-01-01T00:00:00+00:00"
        await service.store.save_job(current)
        expired = await wait_status(service, job.id, {"failed"})
        assert expired.error == "任务已超过期限，已停止后续工作"
        assert expired.artifact is not None
        assert expired.artifact.status in {"failed", "partial"}
    finally:
        await service.stop()


class AssistanceModel(TeamModel):
    def __init__(self):
        super().__init__()
        self.developer_id = None

    async def generate(self, request):
        self.requests.append(request)
        is_personal = "个人助手" in request.instructions
        is_pm = "产品经理" in request.instructions
        receipt = any(
            item.get("result", {}).get("output", {}).get("task_id")
            for item in request.history
            if isinstance(item.get("result"), dict)
            and isinstance(item["result"].get("output"), dict)
        )
        if request.text.startswith("员工任务已返回"):
            action = Action(kind="final", answer="已结合协助结果完成")
        elif receipt:
            action = Action(kind="final", answer="等待协助结果")
        elif is_personal:
            target = self.developer_id if request.text == "需要研发评估" else self.employee_id
            action = Action(
                kind="tool",
                name="delegate_employee",
                arguments={"employee_id": target, "text": "专业工作"},
            )
        elif is_pm:
            action = Action(
                kind="tool", name="request_assistance", arguments={"text": "需要研发评估"}
            )
        else:
            action = Action(kind="final", answer="研发评估结果")
        return Generation(actions=[action], usage=ModelUsage(input_tokens=10, output_tokens=10))


async def test_employee_requests_assistance_through_personal_agent(settings):
    model = AssistanceModel()
    service = await make_service(settings, model)
    try:
        model.developer_id = next(
            a.id
            for a in await service.store.assets("local", "agent")
            if a.data["name"] == "研发工程师"
        )
        root = await service.submit(
            "local", TeamSubmission(text="写产品需求", request_id="assistance")
        )
        final = await wait_status(service, root.id, {"completed", "failed"})
        assert final.status == "completed"
        jobs = await service.store.jobs("local")
        assert len(jobs) == 4
        pm = next(j for j in jobs if j.agent_id == model.employee_id)
        help_job = next(j for j in jobs if j.parent_id == pm.id)
        dev = next(j for j in jobs if j.agent_id == model.developer_id)
        assert dev.parent_id == help_job.id
        assert pm.output == "已结合协助结果完成"
    finally:
        await service.stop()


async def test_interrupted_write_is_not_replayed_after_restart(settings, tmp_path):
    tool = FileTool(tmp_path / "effect.txt", block=True)
    registry = build_tools(settings)
    registry.register(tool)

    class WriteModel(TeamModel):
        async def generate(self, request):
            self.requests.append(request)
            return Generation(
                actions=[Action(kind="tool", name="write_file", arguments={"text": "一次写入"})]
            )

    model = WriteModel()
    service = TeamService(settings, Authenticator(settings.auth), registry, Redactor(), model)
    await service.start()
    await service.bootstrap("local")
    employee = next(
        a for a in await service.store.assets("local", "agent") if not a.data["personal"]
    )
    await service.assets.save_employee(
        "local",
        EmployeeConfig.model_validate(
            {**employee.data, "revision": employee.revision, "tools": ["write_file"]}
        ),
        employee.id,
    )
    await service.changed("local")
    job = await service.submit(
        "local", TeamSubmission(text="写入", request_id="unknown-write", agent_id=employee.id)
    )
    await wait_status(service, job.id, {"waiting"})
    detail = await service.detail("local", job.id)
    await service.respond(
        "local", job.id, detail["interactions"][0]["id"], "approve-write", "allow_once", None
    )
    await asyncio.wait_for(tool.started.wait(), 3)
    await service.stop()
    next_model = WriteModel()
    restarted = TeamService(
        settings, Authenticator(settings.auth), registry, Redactor(), next_model
    )
    await restarted.start()
    try:
        await wait_status(restarted, job.id, {"failed"})
        detail = await restarted.detail("local", job.id)
        assert any(
            item.get("result", {}).get("error", {}).get("code") == "TOOL_OUTCOME_UNKNOWN"
            for item in detail["history"]
            if item.get("result") and item["result"].get("error")
        )
        assert (tmp_path / "effect.txt").read_text(encoding="utf-8") == "一次写入"
        assert next_model.requests == []
    finally:
        await restarted.stop()


def test_management_routes_persist_empty_bindings_and_reject_stale_edits(settings):
    print(
        "\nUT_ALLOCATION "
        + json.dumps(
            {
                "id": "allocation-9",
                "status": "not_applicable",
                "source": "src/orbit/entrypoints/api.py:create_app",
                "reason": "新增服务生命周期装配，不涉及集合容量预分配或按输入规模计算分配大小。",
            }
        )
    )
    app = create_app(settings)
    with TestClient(app) as client:
        inventory = client.get("/v1/personal/inventory")
        assert inventory.status_code == 200
        assert len(inventory.json()["agents"]) == 3
        employee = inventory.json()["agents"][0]
        payload = {**employee["data"], "name": "新的产品经理", "revision": employee["revision"]}
        response = client.put("/v1/personal/agents/" + employee["id"], json=payload)
        assert response.status_code == 200
        assert response.json()["data"]["name"] == "新的产品经理"
        assert response.json()["data"]["tools"] == []
        assert client.put("/v1/personal/agents/" + employee["id"], json=payload).status_code == 409
        for route in ["/", "/manage/skills", "/manage/mcp", "/manage/agents"]:
            response = client.get(route)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/html")


def test_skill_folder_upload_api_registers_skill(settings):
    with TestClient(create_app(settings)) as client:
        files = [
            (
                "files",
                (
                    "SKILL.md",
                    b"---\nname: api-upload\ndescription: api upload\n---\nbody\n",
                    "text/markdown",
                ),
            ),
            ("files", ("scripts/run.py", b"print(1)\n", "text/x-python")),
        ]
        response = client.post("/v1/personal/skills/upload", files=files)
        assert response.status_code == 201, response.text
        data = response.json()["data"]
        assert data["name"] == "api-upload"
        assert data["source"] == "upload:api-upload"
        assert "scripts/run.py" in data["resources"]


def test_management_auth_and_cross_origin_changes_are_rejected(settings, monkeypatch):
    monkeypatch.setenv("TEAM_READER", "r" * 32)
    monkeypatch.setenv("TEAM_MANAGER", "m" * 32)
    settings.auth.enabled = True
    settings.auth.credentials = [
        CredentialConfig(name="reader", token_env="TEAM_READER"),
        CredentialConfig(name="manager", token_env="TEAM_MANAGER", manage_team=True),
    ]
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/personal/inventory").status_code == 401
        assert (
            client.get(
                "/v1/personal/inventory", headers={"Authorization": "Bearer " + "r" * 32}
            ).status_code
            == 403
        )
        allowed = {"Authorization": "Bearer " + "m" * 32}
        assert client.get("/v1/personal/inventory", headers=allowed).status_code == 200
        denied = client.post(
            "/v1/personal/agents",
            headers={**allowed, "Origin": "https://untrusted.invalid"},
            json={"name": "x", "instructions": "x"},
        )
        assert denied.status_code == 403


def test_unknown_mcp_tool_binding_is_rejected_by_management_api(settings):
    print(
        "\nUT_ALLOCATION "
        + json.dumps(
            {
                "id": "allocation-10",
                "status": "not_applicable",
                "source": "src/orbit/entrypoints/team.py:install_team_routes",
                "reason": "注册固定数量的管理路由，没有按用户输入预分配容量或改变集合大小计算。",
            }
        )
    )
    with TestClient(create_app(settings)) as client:
        created = client.post(
            "/v1/personal/mcp", json={"name": "docs", "url": "http://127.0.0.1:1/mcp"}
        )
        assert created.status_code == 201
        record = created.json()
        response = client.post(
            "/v1/personal/agents",
            json={"name": "产品", "instructions": "需求", "mcp": {record["id"]: ["anything"]}},
        )
        assert response.status_code == 422
        assert response.json()["code"] == "MCP_UNAVAILABLE"


async def test_personal_assistant_dispatches_to_connected_external_role(settings, tmp_path):
    from orbit.domain.learning import (
        InstallationProbe,
        InstallationRegistration,
        InstallationSkillsUpdate,
    )

    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(
                name="外部研发",
                engine="claude-code",
                description="负责外部代码实现和验证",
                instructions="使用 Claude Code 完成实现并报告结果",
                workdir=str(tmp_path),
            ),
        )
        nonce = await service.learning.issue_probe("local", installation.id)
        connected = await service.learning.complete_probe(
            installation,
            InstallationProbe(
                nonce=nonce["nonce"],
                engine_version="2.1.145",
                capabilities={"events": ["SessionStart", "Stop"]},
                config_state={},
            ),
        )
        assert connected.connection_state == "connected"
        assert connected.workdir == str(tmp_path)
        installation = connected
        await service.set_installation_skills(
            "local",
            installation.id,
            InstallationSkillsUpdate(
                agent_revision=external_agent.revision, skills=[], web_access=True
            ),
        )
        installation = await service.learning.store.installation("local", installation.id)
        personal = next(
            item for item in await service.store.assets("local", "agent") if item.data["personal"]
        )
        assert external_agent.id in personal.data["delegates"]
        model.employee_id = external_agent.id

        root = await service.submit(
            "local", TeamSubmission(text="请外部研发实现功能", request_id="external-root")
        )
        claim = await claim_external(service, installation)
        child = await service.store.job("local", claim["job_id"])
        assert child.parent_id == root.id
        assert child.executor == "external"
        assert child.installation_id == installation.id
        assert child.lease_id == claim["lease_id"]
        progress = await service.record_remote_progress(
            installation,
            child.id,
            RemoteProgressReport(
                lease_id=claim["lease_id"],
                event=ExecutionProgress(
                    phase="running", message="外部执行中", session_id="engine-session-1"
                ),
            ),
        )
        assert progress == {"accepted": True, "cancelled": False}
        child = await service.store.job("local", child.id)
        assert child.progress is not None and child.progress.message == "外部执行中"
        assert child.engine_session_id == "engine-session-1"
        assert child.checkpoints[-1].message == "外部执行中"
        assert child.checkpoints[-1].attempt == 1
        assert child.budget_started_at is not None
        root_after_progress = await service.store.job("local", root.id)
        assert root_after_progress.budget_started_at == child.budget_started_at
        request = ExecutionRequest.model_validate(claim["request"])
        prompt = render_execution_prompt(request)
        assert "外部研发" in prompt and "负责外部代码实现和验证" in prompt
        assert request.workdir == str(tmp_path)
        assert request.allowed_tools == ["WebSearch", "WebFetch"]

        completed = await service.complete_remote_execution(
            installation,
            child.id,
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="外部实例已完成"),
            ),
        )
        assert completed.status == "completed"
        finished = await wait_status(service, root.id, {"completed"})
        child = await service.store.job("local", child.id)
        assert child.status == "completed"
        assert child.output == "外部实例已完成"
        assert child.notified
        assert finished.output == "已整合员工结果：外部实例已完成"
        returned = [
            request for request in model.requests if request.text.startswith("员工任务已返回")
        ]
        assert returned and returned[-1].inputs["artifact"]["status"] == "completed"
    finally:
        await service.stop()


async def test_trae_cli_instance_can_claim_external_task(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(
                name="mac-traex",
                engine="trae-cli",
                description="查询本机环境",
                instructions="使用 TRAE CLI 完成检查并报告结果",
                workdir=str(tmp_path),
            ),
        )
        nonce = await service.learning.issue_probe("local", installation.id)
        connected = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="0.225.0"),
        )
        model.employee_id = external_agent.id
        root = await service.submit(
            "local", TeamSubmission(text="查询本机 IP", request_id="trae-root")
        )
        claim = await claim_external(service, connected)
        child = await service.store.job("local", claim["job_id"])
        assert child.executor == "external" and child.installation_id == connected.id
        request = ExecutionRequest.model_validate(claim["request"])
        assert request.workdir == str(tmp_path)
        await service.complete_remote_execution(
            connected,
            child.id,
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="10.37.87.251"),
            ),
        )
        finished = await wait_status(service, root.id, {"completed"})
        assert "10.37.87.251" in (finished.output or "")
    finally:
        await service.stop()


async def test_codex_cli_instance_can_claim_external_task(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(
                name="mac-codex",
                engine="codex",
                description="查询本机环境",
                instructions="使用 Codex CLI 完成检查并报告结果",
                workdir=str(tmp_path),
            ),
        )
        assert installation.engine == "codex-cli"
        assert service.execution_backends["codex-cli"].web_tools == ("web_search",)
        nonce = await service.learning.issue_probe("local", installation.id)
        connected = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="0.172.0"),
        )
        model.employee_id = external_agent.id
        root = await service.submit(
            "local", TeamSubmission(text="查询本机 IP", request_id="codex-root")
        )
        claim = await claim_external(service, connected)
        child = await service.store.job("local", claim["job_id"])
        assert child.executor == "external" and child.installation_id == connected.id
        request = ExecutionRequest.model_validate(claim["request"])
        assert request.workdir == str(tmp_path)
        await service.complete_remote_execution(
            connected,
            child.id,
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="10.37.87.251"),
            ),
        )
        finished = await wait_status(service, root.id, {"completed"})
        assert "10.37.87.251" in (finished.output or "")
    finally:
        await service.stop()


async def test_parent_wait_for_external_employee_does_not_expire(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    settings.runtime.harness_budget.timeout_seconds = 0.3
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(name="外部查询", engine="claude-code", workdir=str(tmp_path)),
        )
        nonce = await service.learning.issue_probe("local", installation.id)
        connected = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="2.1.145"),
        )
        model.employee_id = external_agent.id
        root = await service.submit(
            "local", TeamSubmission(text="等待外部员工", request_id="wait-employee")
        )
        for _ in range(100):
            current = await service.store.job("local", root.id)
            if current.waiting_for == "employee":
                break
            await asyncio.sleep(0.01)
        assert current.waiting_for == "employee"
        await asyncio.sleep(0.5)
        waiting = await service.store.job("local", root.id)
        assert waiting.status not in {"failed", "cancelled"}
        assert waiting.waiting_for == "employee"
        claim = await claim_external(service, connected)
        await service.complete_remote_execution(
            connected,
            claim["job_id"],
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="完成"),
            ),
        )
        finished = await wait_status(service, root.id, {"completed"})
        assert finished.status == "completed"
    finally:
        await service.stop()


async def test_external_lease_expires_without_heartbeat(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    settings.learning.execution_lease_timeout_seconds = 0.2
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(name="外部查询", engine="claude-code", workdir=str(tmp_path)),
        )
        nonce = await service.learning.issue_probe("local", installation.id)
        connected = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="2.1.145"),
        )
        model.employee_id = external_agent.id
        root = await service.submit(
            "local", TeamSubmission(text="执行后失联", request_id="lease-expire")
        )
        claim = await claim_external(service, connected)
        failed = await wait_status(service, claim["job_id"], {"failed"}, wait_seconds=5)
        assert "心跳超时" in (failed.error or "")
        assert "结果未知" in (failed.error or "")
        assert failed.lease_id is None
        assert root.id
    finally:
        await service.stop()


async def test_external_heartbeat_renews_lease(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    settings.learning.execution_lease_timeout_seconds = 0.3
    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(name="外部查询", engine="claude-code", workdir=str(tmp_path)),
        )
        nonce = await service.learning.issue_probe("local", installation.id)
        connected = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="2.1.145"),
        )
        model.employee_id = external_agent.id
        root = await service.submit(
            "local", TeamSubmission(text="执行中心跳", request_id="lease-heartbeat")
        )
        claim = await claim_external(service, connected)
        await asyncio.sleep(0.2)
        heartbeat = await service.heartbeat_remote_execution(
            connected,
            claim["job_id"],
            RemoteHeartbeat(lease_id=claim["lease_id"]),
        )
        assert heartbeat == {"accepted": True, "cancelled": False}
        await asyncio.sleep(0.2)
        running = await service.store.job("local", claim["job_id"])
        assert running.status == "running" and running.lease_id == claim["lease_id"]
        await service.complete_remote_execution(
            connected,
            claim["job_id"],
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="完成"),
            ),
        )
        finished = await wait_status(service, root.id, {"completed"})
        assert finished.status == "completed"
    finally:
        await service.stop()


async def test_existing_internal_role_uses_connected_instance_when_bound(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, bound_agent = await service.provision_installation(
            "local",
            InstallationRegistration(
                name="产品经理的 Claude 实例",
                engine="claude-code",
                agent_id=model.employee_id,
                workdir=str(tmp_path),
            ),
        )
        assert bound_agent.id == model.employee_id
        nonce = await service.learning.issue_probe("local", installation.id)
        installation = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="2.1.145"),
        )
        root = await service.submit(
            "local", TeamSubmission(text="请产品经理梳理需求", request_id="existing-role")
        )
        claim = await claim_external(service, installation)
        child = await service.store.job("local", claim["job_id"])
        assert child.parent_id == root.id
        await service.complete_remote_execution(
            installation,
            child.id,
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="实例代产品经理完成"),
            ),
        )
        finished = await wait_status(service, root.id, {"completed"})
        child = next(j for j in await service.store.jobs("local") if j.parent_id == root.id)
        assert child.executor == "external"
        assert child.installation_id == installation.id
        assert claim["request"]["role"] == "产品经理"
        assert claim["request"]["allowed_tools"] == []
        assert finished.output == "已整合员工结果：实例代产品经理完成"
    finally:
        await service.stop()


class ReplayingDelegateModel(TeamModel):
    """模拟模型在同一次根任务里重复提交相同的派单。"""

    def __init__(self):
        super().__init__()
        self.personal_calls = 0

    async def generate(self, request):
        self.requests.append(request)
        usage = ModelUsage(input_tokens=10, output_tokens=10)
        if "个人助手" in request.instructions:
            if request.text.startswith("员工任务已返回"):
                return Generation(
                    actions=[
                        Action(
                            kind="final",
                            answer="已整合员工结果：" + str(request.inputs.get("output")),
                        )
                    ],
                    usage=usage,
                )
            self.personal_calls += 1
            if self.personal_calls <= 2:
                return Generation(
                    actions=[
                        Action(
                            kind="tool",
                            name="delegate_employee",
                            arguments={"employee_id": self.employee_id, "text": "完成需求文档"},
                        )
                    ],
                    usage=usage,
                )
            return Generation(actions=[Action(kind="final", answer="已安排")], usage=usage)
        return Generation(actions=[Action(kind="final", answer="员工结果")], usage=usage)


async def test_repeated_delegation_in_same_root_reuses_active_work(settings):
    model = ReplayingDelegateModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit(
            "local", TeamSubmission(text="写需求", request_id="replayed-delegation")
        )
        finished = await wait_status(service, root.id, {"completed"})
        jobs = await service.store.jobs("local")
        children = [job for job in jobs if job.parent_id == root.id]
        assert len(children) == 1
        assert children[0].work_key is not None
        assert finished.output == "已整合员工结果：员工结果"
        detail = await service.detail("local", root.id)
        delegate_calls = [
            item
            for item in detail["history"]
            if isinstance(item.get("action"), dict)
            and item["action"].get("name") == "delegate_employee"
        ]
        assert len(delegate_calls) == 2
    finally:
        await service.stop()


async def test_task_failure_budget_breaks_repeated_model_response_limit(settings):
    from orbit.llm.base import PlanningError

    class FailingModel:
        def __init__(self):
            self.calls = 0

        async def generate(self, request):
            self.calls += 1
            await asyncio.sleep(0.05)
            raise PlanningError("模型流超过响应上限", "MODEL_RESPONSE_LIMIT")

        async def close(self):
            pass

    settings.runtime.harness_budget.max_errors = 50
    model = FailingModel()
    service = await make_service(settings, model)
    try:
        root = await service.submit(
            "local", TeamSubmission(text="会反复失败的任务", request_id="failure-budget")
        )
        failed = await wait_status(service, root.id, {"failed"}, wait_seconds=8)
        assert failed.error and "MODEL_RESPONSE_LIMIT" in failed.error
        assert failed.budget_state.failure_counts["MODEL_RESPONSE_LIMIT"] >= 3
        assert failed.artifact is not None and failed.artifact.status == "failed"
        assert model.calls < 8
    finally:
        await service.stop()


async def test_external_root_can_resume_from_saved_engine_session(settings, tmp_path):
    from orbit.domain.learning import InstallationProbe, InstallationRegistration

    model = TeamModel()
    service = await make_service(settings, model)
    try:
        installation, _, external_agent = await service.provision_installation(
            "local",
            InstallationRegistration(
                name="可直接派单的外部角色",
                engine="claude-code",
                workdir=str(tmp_path),
            ),
        )
        nonce = await service.learning.issue_probe("local", installation.id)
        installation = await service.learning.complete_probe(
            installation,
            InstallationProbe(nonce=nonce["nonce"], engine_version="2.1.145"),
        )
        root = await service.submit(
            "local",
            TeamSubmission(
                text="外部根任务",
                request_id="external-root-resume",
                agent_id=external_agent.id,
            ),
        )
        claim = await claim_external(service, installation)
        assert claim["request"]["resume_session_id"] is None
        await service.record_remote_progress(
            installation,
            claim["job_id"],
            RemoteProgressReport(
                lease_id=claim["lease_id"],
                event=ExecutionProgress(
                    phase="running", message="执行中", session_id="session-to-resume"
                ),
            ),
        )
        await service.complete_remote_execution(
            installation,
            claim["job_id"],
            RemoteCompletionReport(
                lease_id=claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="第一次结果"),
            ),
        )
        first = await wait_status(service, root.id, {"completed"})
        assert first.output == "第一次结果"
        assert first.attempt == 1
        assert first.engine_session_id == "session-to-resume"
        assert (await service.detail("local", root.id))["resume_external_available"] is False
        await asyncio.sleep(0.05)

        interrupted = await service.store.job("local", root.id)
        interrupted.status = "failed"
        interrupted.error = "服务重启时外部任务被中断，结果未知，请先核对后再重新派单"
        interrupted.artifact = None
        interrupted.notified = False
        await service.store.save_job(interrupted, "simulated_interrupt")
        assert (await service.detail("local", root.id))["resume_external_available"] is True

        resumed = await service.resume_external("local", root.id)
        assert resumed.status == "queued" and resumed.attempt == 2
        assert resumed.engine_session_id == "session-to-resume"
        assert resumed.budget_started_at is not None
        second_claim = await claim_external(service, installation)
        assert second_claim["request"]["resume_session_id"] == "session-to-resume"
        await service.complete_remote_execution(
            installation,
            second_claim["job_id"],
            RemoteCompletionReport(
                lease_id=second_claim["lease_id"],
                artifact=ResultArtifact(status="completed", summary="第二次结果"),
            ),
        )
        again = await wait_status(service, root.id, {"completed"})
        assert again.output == "第二次结果"
        assert again.artifact is not None and again.artifact.status == "completed"
    finally:
        await service.stop()
