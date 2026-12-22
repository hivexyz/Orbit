"""真实账本验证配置隔离、历史版本、受控导入和人工确认工具权限。"""

import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from orbit.application.factory import build_tools
from orbit.application.team_assets import TeamAssets, mcp_tool_name
from orbit.domain.learning import AgentInstallation
from orbit.domain.team import EmployeeConfig, McpRegistration, SkillEdit, TeamError, TeamJob
from orbit.security.redaction import Redactor
from orbit.storage.learning import LearningStore
from orbit.storage.sqlite import TaskStore
from orbit.storage.team import TeamStore


def snapshot_text(directory, name):
    return Path(directory, name).read_text(encoding="utf-8")


@pytest.fixture
async def team(settings):
    ledger = TaskStore(settings.runtime, Redactor())
    await ledger.open()
    store = TeamStore(ledger)
    await store.initialize()
    try:
        yield store, TeamAssets(store, settings, build_tools(settings))
    finally:
        await ledger.close()


async def test_asset_versions_owner_isolation_and_stale_update(team):
    store, _ = team
    first = await store.save_asset("alice", "skill", {"content": "第一版\n"})
    second = await store.save_asset(
        "alice",
        "skill",
        {"content": "第二版\n"},
        asset_id=first.id,
        expected_revision=1,
    )
    assert second.revision == 2
    assert (await store.asset("alice", "skill", first.id, 1)).data == {"content": "第一版\n"}
    assert (await store.asset("alice", "skill", first.id)).data == {"content": "第二版\n"}
    with pytest.raises(TeamError) as denied:
        await store.asset("bob", "skill", first.id)
    assert denied.value.code == "ASSET_NOT_FOUND"
    with pytest.raises(TeamError) as stale:
        await store.save_asset("alice", "skill", {}, asset_id=first.id, expected_revision=1)
    assert stale.value.code == "STALE_CONFIG"
    assert await store.events("bob") == []
    events = await store.events("alice")
    assert len(events) == 2
    assert [event.data["revision"] for event in events] == [1, 2]


async def test_only_one_personal_agent_can_be_enabled(team):
    store, assets = team
    one = await assets.save_employee(
        "alice", EmployeeConfig(name="个人助手", instructions="协调", personal=True)
    )
    with pytest.raises(TeamError) as conflict:
        await assets.save_employee(
            "alice", EmployeeConfig(name="另一个", instructions="协调", personal=True)
        )
    assert conflict.value.code == "PERSONAL_EXISTS"
    await assets.toggle("alice", "agent", one.id, one.revision, False)
    two = await assets.save_employee(
        "alice", EmployeeConfig(name="新的入口", instructions="协调", personal=True)
    )
    assert two.enabled
    assert len(await store.assets("alice", "agent")) == 2


async def test_concurrent_duplicate_submission_is_one_persistent_job(team):
    store, _ = team
    jobs = [
        TeamJob(owner="alice", agent_id="employee", agent_revision=1, request_id="one", text="实现")
        for _ in range(8)
    ]
    results = await asyncio.gather(*(store.create_job(job) for job in jobs))
    assert sum(created for _, created in results) == 1
    assert len({job.id for job, _ in results}) == 1
    assert len(await store.jobs("alice")) == 1
    assert len(await store.events("alice")) == 1
    conflict = jobs[0].model_copy(update={"text": "不同的任务"})
    with pytest.raises(TeamError) as rejected:
        await store.create_job(conflict)
    assert rejected.value.code == "REQUEST_CONFLICT"


async def test_cancelled_job_cannot_be_overwritten_by_stale_worker(team):
    store, _ = team
    job, _ = await store.create_job(
        TeamJob(owner="alice", agent_id="dev", agent_revision=1, request_id="job", text="实现")
    )
    old = await store.job("alice", job.id)
    cancelled = await store.save_job(job.model_copy(update={"status": "cancelled"}))
    with pytest.raises(TeamError) as stale:
        await store.save_job(old.model_copy(update={"status": "completed", "output": "旧结果"}))
    assert stale.value.code == "STALE_JOB"
    assert (await store.job("alice", job.id)).status == "cancelled"
    assert cancelled.revision == 2


async def test_skill_snapshot_and_edit_preserve_source_and_old_revision(team, tmp_path):
    store, assets = team
    source = tmp_path / "report-writing"
    source.mkdir()
    original = "---\nname: report-writing\ndescription: 编写报告\n---\n第一版方法。\n"
    changed = "---\nname: report-writing\ndescription: 编写报告\n---\n第二版方法。\n"
    (source / "SKILL.md").write_text(original, encoding="utf-8")
    (source / "reference.txt").write_text("数据口径\n", encoding="utf-8")
    first = await assets.register_skill("alice", str(source))
    second = await assets.edit_skill("alice", first.id, SkillEdit(revision=1, content=changed))
    assert (source / "SKILL.md").read_text(encoding="utf-8") == original
    assert snapshot_text(first.data["directory"], "SKILL.md") == original
    assert snapshot_text(second.data["directory"], "SKILL.md") == changed
    assert snapshot_text(second.data["directory"], "reference.txt") == "数据口径\n"
    assert (await store.asset("alice", "skill", first.id, 1)).data["content"] == original
    assert second.data["content_hash"] != first.data["content_hash"]
    with pytest.raises(TeamError) as stale:
        await assets.edit_skill("alice", first.id, SkillEdit(revision=1, content=original))
    assert stale.value.code == "STALE_CONFIG"


async def test_skill_symlink_is_rejected_before_import(team, tmp_path, make_symlink):
    _, assets = team
    source = tmp_path / "unsafe"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: unsafe\ndescription: 示例\n---\n内容\n")
    secret = tmp_path / "private.txt"
    secret.write_text("不应复制\n")
    make_symlink(source / "reference.txt", secret)
    with pytest.raises(TeamError) as denied:
        await assets.register_skill("alice", str(source))
    assert denied.value.code == "SKILL_PATH_DENIED"


async def test_empty_capability_lists_do_not_inherit_and_bad_binding_rejected(team):
    store, assets = team
    employee = await assets.save_employee("alice", EmployeeConfig(name="员工", instructions="分析"))
    assert employee.data["skills"] == []
    assert employee.data["mcp"] == {}
    assert employee.data["tools"] == []
    with pytest.raises(TeamError) as missing:
        await assets.save_employee(
            "alice", EmployeeConfig(name="员工", instructions="分析", skills=["private"])
        )
    assert missing.value.code == "ASSET_NOT_FOUND"
    with pytest.raises(TeamError) as delegation:
        await assets.save_employee(
            "alice", EmployeeConfig(name="员工", instructions="分析", delegates=[employee.id])
        )
    assert delegation.value.code == "DELEGATION_POLICY"
    assert len(await store.assets("alice", "agent")) == 1


async def test_mcp_tools_require_human_confirmation_and_explicit_binding(team):
    store, assets = team
    connection = await store.save_asset(
        "alice",
        "mcp",
        {
            "name": "文档",
            "url": "http://127.0.0.1:8001/mcp",
            "credential_env": None,
            "status": "ready",
            "error": None,
            "tools": [
                {
                    "name": "read",
                    "description": "读取",
                    "input_schema": {"type": "object"},
                    "permission": "writable",
                    "confirmed": False,
                }
            ],
        },
    )
    with pytest.raises(TeamError) as denied:
        await assets.save_employee(
            "alice", EmployeeConfig(name="产品", instructions="需求", mcp={connection.id: ["read"]})
        )
    assert denied.value.code == "MCP_TOOL_UNAVAILABLE"
    from orbit.domain.team import McpToolPolicy

    updated = await assets.confirm_tools(
        "alice", connection.id, McpToolPolicy(revision=1, permissions={"read": "readonly"})
    )
    employee = await assets.save_employee(
        "alice", EmployeeConfig(name="产品", instructions="需求", mcp={updated.id: ["read"]})
    )
    assert employee.data["mcp"] == {connection.id: ["read"]}
    assert mcp_tool_name("first", "read") != mcp_tool_name("second", "read")


@pytest.mark.parametrize(
    "url", ["file:///etc/passwd", "https://name:secret@host/mcp", "http://host/mcp?token=x"]
)
def test_mcp_registration_rejects_credentials_in_address(url):
    with pytest.raises(TeamError) as denied:
        TeamAssets.validate_connection(McpRegistration(name="连接", url=url))
    assert denied.value.code == "MCP_URL_INVALID"


def test_employee_config_rejects_ambiguous_duplicates_and_blank_instructions():
    with pytest.raises(ValidationError):
        EmployeeConfig(name="研发", instructions="实现", tools=["read", "read"])
    with pytest.raises(ValidationError):
        EmployeeConfig(name="研发", instructions=" ")


async def test_delete_agent_blocks_active_jobs_and_cleans_delegates_and_installations(team):
    store, assets = team
    learning = LearningStore(store.ledger)
    await learning.initialize()
    worker = await assets.save_employee(
        "alice", EmployeeConfig(name="执行员工", instructions="执行任务")
    )
    personal = await assets.save_employee(
        "alice",
        EmployeeConfig(name="个人助手", instructions="协调", personal=True, delegates=[worker.id]),
    )
    await learning.create_installation(
        AgentInstallation(
            owner="alice",
            name="执行实例",
            engine="trae-cli",
            agent_id=worker.id,
        ),
        "token-hash",
        "token-prefix",
    )
    active, _ = await store.create_job(
        TeamJob(
            owner="alice",
            agent_id=worker.id,
            agent_revision=1,
            request_id="active-job",
            text="执行中",
        )
    )
    with pytest.raises(TeamError) as busy:
        await assets.delete_agent("alice", worker.id)
    assert busy.value.code == "AGENT_BUSY"
    with pytest.raises(TeamError) as stale:
        await assets.delete_agent("alice", worker.id, revision=worker.revision + 1)
    assert stale.value.code == "STALE_CONFIG"
    cancelled = await store.save_job(active.model_copy(update={"status": "cancelled"}))
    assert cancelled.status == "cancelled"
    deleted = await assets.delete_agent("alice", worker.id, revision=worker.revision)
    assert deleted.id == worker.id
    remaining = await store.assets("alice", "agent")
    assert [item.id for item in remaining] == [personal.id]
    assert remaining[0].revision == personal.revision + 1
    assert remaining[0].data["delegates"] == []
    assert await learning.installations("alice") == []
    assert await learning.installation_by_token("token-hash") is None
    events = await store.events("alice")
    assert any(event.kind == "agent_deleted" and event.subject_id == worker.id for event in events)


async def test_uploaded_skill_folder_accepts_nested_resources(team):
    store, assets = team
    content = "---\nname: upload-skill\ndescription: 上传方法\n---\n正文\n"
    record = await assets.register_skill_files(
        "alice",
        [
            ("my-folder/SKILL.md", content.encode()),
            ("my-folder/scripts/run.py", b"print('ok')\n"),
        ],
    )
    assert record.data["name"] == "upload-skill"
    assert record.data["source"] == "upload:upload-skill"
    assert record.data["resources"] == ["scripts/run.py"]
    assert (Path(record.data["directory"]) / "scripts/run.py").read_text(encoding="utf-8") == (
        "print('ok')\n"
    )
    with pytest.raises(TeamError) as denied:
        await assets.register_skill_files("alice", [("../evil/SKILL.md", content.encode())])
    assert denied.value.code == "SKILL_PATH_DENIED"


async def test_configuration_survives_restart(settings):
    first = TaskStore(settings.runtime, Redactor())
    await first.open()
    store = TeamStore(first)
    await store.initialize()
    asset = await store.save_asset("alice", "skill", {"content": "历史内容\n"})
    await first.close()
    second = TaskStore(settings.runtime, Redactor())
    await second.open()
    try:
        restored = TeamStore(second)
        await restored.initialize()
        assert (await restored.asset("alice", "skill", asset.id)).data == {"content": "历史内容\n"}
        assert len(await restored.events("alice")) == 1
    finally:
        await second.close()
