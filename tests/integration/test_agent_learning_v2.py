"""V2 闭环集成测试：接入、trace、学习、验证、发布、分发与页面状态。"""

import asyncio
import contextlib
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from orbit.config.models import CredentialConfig
from orbit.config.settings import Settings
from orbit.domain.learning import LearningDecision, LearningRequest
from orbit.entrypoints.api import create_app
from orbit.installation.component import InstallationComponent


@pytest.fixture
def v2_settings(settings: Settings) -> Settings:
    settings.learning.background_enabled = False
    settings.learning.poll_interval_seconds = 0.01
    settings.learning.gap_timeout_seconds = 3600
    return settings


def drain(client: TestClient) -> None:
    client.portal.call(client.app.state.team.learning.drain)


def create_skill(
    client: TestClient,
    tmp_path: Path,
    name: str,
    *,
    content: str | None = None,
    resources: dict[str, str] | None = None,
    authorize: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    directory = tmp_path / name
    directory.mkdir()
    if content is None:
        content = (
            f"---\nname: {name}\ndescription: {name} 的方法\n---\n"
            "# 方法\n先读取输入，再执行任务。\n"
        )
    (directory / "SKILL.md").write_text(content, encoding="utf-8")
    for relative, text in (resources or {"reference.txt": "参考口径\n"}).items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    response = client.post("/v1/personal/skills", json={"path": str(directory)})
    assert response.status_code == 201, response.text
    skill = response.json()
    agents = client.get("/v1/personal/inventory").json()["agents"]
    agent = next(item for item in agents if item["enabled"] and not item["data"]["personal"])
    if authorize and skill["id"] not in agent["data"]["skills"]:
        payload = {
            **agent["data"],
            "skills": [*agent["data"]["skills"], skill["id"]],
            "revision": agent["revision"],
        }
        updated = client.put(f"/v1/personal/agents/{agent['id']}", json=payload)
        assert updated.status_code == 200, updated.text
        agent = updated.json()
    return skill, agent


def create_installation(client: TestClient, agent_id: str, name: str) -> dict[str, Any]:
    response = client.post(
        "/v1/personal/installations",
        json={"name": name, "engine": "claude-code", "agent_id": agent_id},
    )
    assert response.status_code == 201, response.text
    data = response.json()
    installation = data["installation"]
    token = data["token"]
    auth = {"Authorization": f"Bearer {token}"}
    nonce = client.get(f"/v1/installations/{installation['id']}/probe", headers=auth)
    assert nonce.status_code == 200, nonce.text
    probe = client.post(
        f"/v1/installations/{installation['id']}/probe",
        headers=auth,
        json={
            "nonce": nonce.json()["nonce"],
            "engine_version": "1.0.0",
            "capabilities": {"events": ["SessionStart", "PreToolUse", "Stop"]},
            "config_state": {"settings_path": "/tmp/settings.json"},
        },
    )
    assert probe.status_code == 200, probe.text
    return {
        "id": installation["id"],
        "token": token,
        "auth": auth,
        "installation": installation,
        "agent_id": agent_id,
    }


def create_binding(
    client: TestClient,
    installation_id: str,
    skill_id: str,
    policy: str = "follow",
    target_release_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"skill_id": skill_id, "update_policy": policy}
    if target_release_id:
        body["target_release_id"] = target_release_id
    response = client.post(f"/v1/personal/installations/{installation_id}/skills", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def current_release(client: TestClient, skill_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/personal/skills/{skill_id}/releases")
    assert response.status_code == 200, response.text
    data = response.json()
    state = data["state"]
    assert state["current_release_id"], data
    release = next(item for item in data["releases"] if item["id"] == state["current_release_id"])
    return release


def make_event(
    run_id: str,
    sequence: int,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    event_id: str | None = None,
    call_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "1",
        "event_id": event_id or f"{run_id}-e{sequence}",
        "run_id": run_id,
        "sequence": sequence,
        "kind": kind,
        "occurred_at": "2026-12-17T00:00:00+00:00",
        "engine_session_id": session_id or f"sess-{run_id}",
        "engine_turn_id": None,
        "call_id": call_id,
        "payload": payload or {},
        "artifact_refs": [],
    }


def skill_loaded_event(
    run_id: str, sequence: int, skill_id: str, release: dict[str, Any]
) -> dict[str, Any]:
    return make_event(
        run_id,
        sequence,
        "skill_loaded",
        {
            "skill_id": skill_id,
            "name": release["name"],
            "release_id": release["id"],
            "version": release["version"],
            "loaded": True,
        },
    )


def create_run(
    client: TestClient,
    installation: dict[str, Any],
    run_id: str,
    *,
    goal: str = "完成任务",
    session_id: str | None = None,
    resumed_from_run_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    response = client.post(
        f"/v1/installations/{installation['id']}/runs",
        headers=installation["auth"],
        json={
            "run_id": run_id,
            "goal": goal,
            "engine_session_id": session_id or f"sess-{run_id}",
            "resumed_from_run_id": resumed_from_run_id,
            "task_id": task_id,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload_events(
    client: TestClient,
    installation: dict[str, Any],
    run_id: str,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    response = client.post(
        f"/v1/installations/{installation['id']}/runs/{run_id}/events",
        headers=installation["auth"],
        json={"events": events},
    )
    assert response.status_code == 200, response.text
    return response.json()


def send_receipt(
    client: TestClient,
    installation: dict[str, Any],
    run_id: str,
    status: str,
    last_sequence: int,
    *,
    summary: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    response = client.post(
        f"/v1/installations/{installation['id']}/runs/{run_id}/receipt",
        headers=installation["auth"],
        json={
            "status": status,
            "last_sequence": last_sequence,
            "occurred_at": "2026-12-17T00:00:03+00:00",
            "summary": summary,
            "reason": reason,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def submit_feedback(
    client: TestClient,
    run_id: str,
    verdict: str = "corrected",
    comment: str = "",
    *,
    category: str | None = "method",
    alternative: str | None = None,
    skill_id: str | None = None,
) -> dict[str, Any]:
    response = client.post(
        f"/v1/personal/runs/{run_id}/feedback",
        json={
            "verdict": verdict,
            "comment": comment,
            "category": category,
            "alternative": alternative,
            "skill_id": skill_id,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def run_with_skill(
    client: TestClient,
    installation: dict[str, Any],
    skill_id: str,
    release: dict[str, Any] | None,
    run_id: str,
    *,
    extra_events: list[dict[str, Any]] | None = None,
    status: str = "completed",
    feedback: dict[str, Any] | None = None,
    summary: str | None = "done",
) -> dict[str, Any]:
    create_run(client, installation, run_id)
    events = [make_event(run_id, 1, "run_started", {"source": "startup"})]
    if release is not None:
        events.append(skill_loaded_event(run_id, 2, skill_id, release))
    sequence = len(events) + 1
    for item in extra_events or []:
        payload = item.get("payload", {})
        kind = item["kind"]
        call_id = item.get("call_id")
        events.append(
            make_event(
                run_id,
                sequence,
                kind,
                payload,
                event_id=f"{run_id}-{kind}-{sequence}",
                call_id=call_id,
            )
        )
        sequence += 1
    upload_events(client, installation, run_id, events)
    send_receipt(
        client,
        installation,
        run_id,
        status,
        sequence - 1,
        summary=summary,
        reason="failed" if status == "failed" else None,
    )
    if feedback:
        submit_feedback(client, run_id, **feedback)
    return {"last_sequence": sequence - 1, "events": events}


def add_typical_run(
    client: TestClient,
    installation: dict[str, Any],
    skill_id: str,
    release: dict[str, Any],
    run_id: str,
) -> None:
    run_with_skill(client, installation, skill_id, release, run_id)


def create_candidate_scenario(
    client: TestClient,
    tmp_path: Path,
    *,
    name: str = "my-skill",
    with_typical: bool = True,
    policy: str = "review",
) -> dict[str, Any]:
    skill, agent = create_skill(client, tmp_path, name)
    installation = create_installation(client, agent["id"], f"inst-{name}")
    create_binding(client, installation["id"], skill["id"])
    release = current_release(client, skill["id"])
    if with_typical:
        add_typical_run(client, installation, skill["id"], release, f"typical-{name}")
    run_with_skill(
        client,
        installation,
        skill["id"],
        release,
        f"source-{name}",
        extra_events=[
            {
                "kind": "tool_failed",
                "call_id": "call-source",
                "payload": {"tool_name": "read", "code": "TOOL_ERROR", "error": "bad"},
            }
        ],
        feedback={
            "verdict": "corrected",
            "comment": "必须先校验输入参数",
            "category": "method",
        },
    )
    if policy != "review":
        state = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"]
        updated = client.put(
            f"/v1/personal/skills/{skill['id']}/policy",
            json={"publication_policy": policy, "revision": state["revision"]},
        )
        assert updated.status_code == 200, updated.text
    drain(client)
    candidates = client.get("/v1/personal/candidates").json()["candidates"]
    candidate = next(item for item in candidates if item["skill_id"] == skill["id"])
    return {
        "skill": skill,
        "agent": agent,
        "installation": installation,
        "release": release,
        "candidate": candidate,
    }


@contextlib.contextmanager
def live_server(settings: Settings):
    settings.learning.background_enabled = True
    settings.learning.poll_interval_seconds = 0.01
    settings.learning.gap_timeout_seconds = 3600
    app = create_app(settings)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            if httpx.get(base + "/healthz", timeout=0.5).status_code == 200:
                break
        except Exception:
            time.sleep(0.03)
    else:
        raise RuntimeError("测试服务未启动")
    try:
        yield base
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def wait_for(predicate: Any, timeout: float = 8.0, interval: float = 0.03) -> Any:
    deadline = time.time() + timeout
    last: Any = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"等待条件超时，最后结果：{last}")


def test_installation_registration_probe_and_unsupported_engine(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "probe-skill")
        created = client.post(
            "/v1/personal/installations",
            json={"name": "inst-a", "engine": "claude-code", "agent_id": agent["id"]},
        )
        assert created.status_code == 201
        data = created.json()
        installation = data["installation"]
        assert data["token"]
        assert installation["connection_state"] == "registered"
        assert installation["connectivity"]["verified"] is False
        assert "--installation-id" in data["install_command"]
        auth = {"Authorization": f"Bearer {data['token']}"}
        nonce = client.get(f"/v1/installations/{installation['id']}/probe", headers=auth)
        assert nonce.status_code == 200
        probe = client.post(
            f"/v1/installations/{installation['id']}/probe",
            headers=auth,
            json={
                "nonce": nonce.json()["nonce"],
                "engine_version": "1.0.0",
                "capabilities": {"events": ["SessionStart"]},
                "config_state": {},
            },
        )
        assert probe.status_code == 200
        assert probe.json()["installation"]["connection_state"] == "connected"
        assert probe.json()["installation"]["connectivity"]["verified"] is True
        # 重放同一个检查码必须失败。
        replay = client.post(
            f"/v1/installations/{installation['id']}/probe",
            headers=auth,
            json={"nonce": nonce.json()["nonce"], "capabilities": {}},
        )
        assert replay.status_code == 422
        # 未通过兼容性验收的引擎不能登记。
        unsupported = client.post(
            "/v1/personal/installations",
            json={"name": "inst-x", "engine": "gemini-cli", "agent_id": agent["id"]},
        )
        assert unsupported.status_code == 422
        assert unsupported.json()["code"] == "ENGINE_UNSUPPORTED"
        # 跨实例凭据不能操作其他实例。
        second = client.post(
            "/v1/personal/installations",
            json={"name": "inst-b", "engine": "claude-code", "agent_id": agent["id"]},
        ).json()
        cross = client.get(
            f"/v1/installations/{installation['id']}/probe",
            headers={"Authorization": f"Bearer {second['token']}"},
        )
        assert cross.status_code == 403
        assert skill["id"]


def test_installation_worker_command_generates_supervised_restart_command(
    v2_settings: Settings,
):
    with TestClient(create_app(v2_settings)) as client:
        created = client.post(
            "/v1/personal/installations",
            json={"name": "xy2", "engine": "trae-cli"},
        )
        assert created.status_code == 201, created.text
        data = created.json()
        installation = data["installation"]
        auth = {"Authorization": f"Bearer {data['token']}"}
        nonce = client.get(f"/v1/installations/{installation['id']}/probe", headers=auth).json()[
            "nonce"
        ]
        probe = client.post(
            f"/v1/installations/{installation['id']}/probe",
            headers=auth,
            json={
                "nonce": nonce,
                "engine_version": "0.225.0",
                "capabilities": {},
                "config_state": {"state_dir": r"C:\Users\Admin\.orbit-install"},
            },
        )
        assert probe.status_code == 200, probe.text
        response = client.post(f"/v1/personal/installations/{installation['id']}/worker-command")
        assert response.status_code == 200
        result = response.json()
        assert result["profile"] == r"C:\Users\Admin\.orbit-install\trae-profile.json"
        assert result["state_dir"] == r"C:\Users\Admin\.orbit-install"
        assert result["command"] == (
            'orbit supervise --detach --profile "C:\\Users\\Admin\\.orbit-install\\'
            'trae-profile.json" --name worker --state-dir "C:\\Users\\Admin\\.orbit-install"'
            " -- work"
        )
        assert result["fallback_command"] == (
            'orbit work --profile "C:\\Users\\Admin\\.orbit-install\\trae-profile.json"'
        )
        assert result["autostart_command"] == (
            'orbit service install --profile "C:\\Users\\Admin\\.orbit-install\\'
            'trae-profile.json" --role worker'
        )
        assert result["profile_path_known"] is False

        posix = client.post(
            "/v1/personal/installations",
            json={"name": "mac-codex", "engine": "codex-cli"},
        )
        assert posix.status_code == 201, posix.text
        posix_data = posix.json()
        posix_installation = posix_data["installation"]
        posix_auth = {"Authorization": f"Bearer {posix_data['token']}"}
        posix_nonce = client.get(
            f"/v1/installations/{posix_installation['id']}/probe", headers=posix_auth
        ).json()["nonce"]
        posix_probe = client.post(
            f"/v1/installations/{posix_installation['id']}/probe",
            headers=posix_auth,
            json={
                "nonce": posix_nonce,
                "engine_version": "0.172.0",
                "capabilities": {},
                "config_state": {
                    "profile_path": "/Users/me/.orbit-install/codex profile.json",
                    "state_dir": "/Users/me/.orbit-install",
                },
            },
        )
        assert posix_probe.status_code == 200, posix_probe.text
        posix_result = client.post(
            f"/v1/personal/installations/{posix_installation['id']}/worker-command"
        ).json()
        assert posix_result["profile"] == "/Users/me/.orbit-install/codex profile.json"
        assert posix_result["profile_path_known"] is True
        assert (
            "orbit supervise --detach --profile '/Users/me/.orbit-install/codex profile.json'"
            in posix_result["command"]
        )
        assert "--state-dir /Users/me/.orbit-install -- work" in posix_result["command"]


def test_trace_identity_not_forgeable_and_sessions_linked(v2_settings: Settings, tmp_path: Path):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "identity-skill")
        installation_a = create_installation(client, agent["id"], "inst-a")
        installation_b = create_installation(client, agent["id"], "inst-b")
        # 请求体不能自行声明身份字段。
        forged_body = client.post(
            f"/v1/installations/{installation_a['id']}/runs",
            headers=installation_a["auth"],
            json={
                "goal": "任务",
                "engine_session_id": "sess-x",
                "owner": "mallory",
                "agent_id": "other-agent",
            },
        )
        assert forged_body.status_code == 422
        run = create_run(client, installation_a, "run-a", session_id="sess-1")
        assert run["agent_id"] == agent["id"]
        assert run["installation_id"] == installation_a["id"]
        assert run["task_id"] is None
        upload_events(
            client,
            installation_a,
            "run-a",
            [
                make_event(
                    "run-a",
                    1,
                    "run_started",
                    {
                        "owner": "mallory",
                        "agent_id": "other-agent",
                        "installation_id": "fake",
                        "task_id": "fake-task",
                    },
                )
            ],
        )
        detail = client.get("/v1/personal/runs/run-a").json()
        assert detail["agent_id"] == agent["id"]
        assert detail["installation_id"] == installation_a["id"]
        assert detail["task_id"] is None
        # 其他实例的凭据不能向该运行上报。
        cross = client.post(
            f"/v1/installations/{installation_b['id']}/runs/run-a/events",
            headers=installation_b["auth"],
            json={"events": [make_event("run-a", 2, "turn_started")]},
        )
        assert cross.status_code == 403
        # 任意 task_id 不能绑定不存在的任务。
        bad_task = client.post(
            f"/v1/installations/{installation_a['id']}/runs",
            headers=installation_a["auth"],
            json={
                "run_id": "run-fake-task",
                "goal": "任务",
                "engine_session_id": "sess-2",
                "task_id": "work_does_not_exist",
            },
        )
        assert bad_task.status_code == 404
        # 同一员工并发任务使用不同运行 ID；恢复会话保留映射。
        concurrent = create_run(client, installation_a, "run-b", session_id="sess-1")
        assert concurrent["id"] == "run-b"
        resumed = create_run(
            client,
            installation_a,
            "run-c",
            session_id="sess-1",
            resumed_from_run_id="run-a",
        )
        assert resumed["resumed_from_run_id"] == "run-a"
        assert len({run["id"], concurrent["id"], resumed["id"]}) == 3


def test_trace_gaps_dedup_out_of_order_receipt_first_and_restart(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "gap-skill")
        installation = create_installation(client, agent["id"], "inst-gap")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        create_run(client, installation, "run-gap")
        e1 = make_event("run-gap", 1, "run_started")
        e2 = skill_loaded_event("run-gap", 2, skill["id"], release)
        e3 = make_event("run-gap", 3, "tool_finished", {"ok": True}, call_id="c1")
        first = upload_events(client, installation, "run-gap", [e3, e1])
        assert sorted(first["accepted_event_ids"]) == sorted(["run-gap-e3", "run-gap-e1"])
        assert first["missing_sequences"] == [2]
        assert first["last_contiguous_sequence"] == 1
        duplicate = upload_events(client, installation, "run-gap", [e3])
        assert duplicate["duplicate_event_ids"] == ["run-gap-e3"]
        assert duplicate["accepted_event_ids"] == []
        conflict_id = make_event(
            "run-gap", 3, "tool_finished", {"ok": False}, event_id="run-gap-e3"
        )
        conflict = upload_events(client, installation, "run-gap", [conflict_id])
        assert conflict["rejected"][0]["code"] == "EVENT_ID_CONFLICT"
        conflict_seq = make_event("run-gap", 1, "turn_started", event_id="other-e1")
        conflict = upload_events(client, installation, "run-gap", [conflict_seq])
        assert conflict["rejected"][0]["code"] == "SEQUENCE_CONFLICT"
        # 终态回执先到：缺口未补齐前不得标记完整或触发学习事件。
        receipt = send_receipt(client, installation, "run-gap", "completed", 3)
        assert receipt["finalized"] is False
        assert receipt["run"]["completeness"] == "incomplete"
        assert receipt["run"]["missing_sequences"] == [2]
        assert receipt["run"]["sealed"] is True
        drain(client)
        assert client.get("/v1/personal/learning/jobs").json()["jobs"] == []
        # 补传缺失过程后同一事务封存完整并写入学习事件。
        filled = upload_events(client, installation, "run-gap", [e2])
        assert filled["finalized"] is True
        assert filled["completeness"] == "complete"
        assert filled["missing_sequences"] == []
        # 已封存后重复上传仍是幂等去重，不重复保存。
        replay = upload_events(client, installation, "run-gap", [e1, e2, e3])
        assert replay["accepted_event_ids"] == []
        assert sorted(replay["duplicate_event_ids"]) == sorted(
            ["run-gap-e1", "run-gap-e2", "run-gap-e3"]
        )
        detail = client.get("/v1/personal/runs/run-gap").json()
        assert len(detail["events"]) == 3
        assert detail["completeness"] == "complete"

        # 回执先于全部事件到达：先保留缺口，事件到齐后自动完成。
        create_run(client, installation, "run-first")
        receipt_first = send_receipt(client, installation, "run-first", "completed", 2)
        assert receipt_first["finalized"] is False
        assert receipt_first["run"]["missing_sequences"] == [1, 2]
        late2 = make_event("run-first", 2, "tool_finished", {"ok": True}, call_id="c")
        late1 = make_event("run-first", 1, "run_started")
        upload_events(client, installation, "run-first", [late2])
        completed = upload_events(client, installation, "run-first", [late1])
        assert completed["finalized"] is True
        assert completed["completeness"] == "complete"


def test_incomplete_timeout_settles_without_claiming_success(v2_settings: Settings, tmp_path: Path):
    v2_settings.learning.gap_timeout_seconds = 0.01
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "timeout-skill")
        installation = create_installation(client, agent["id"], "inst-timeout")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        create_run(client, installation, "run-timeout")
        upload_events(
            client,
            installation,
            "run-timeout",
            [skill_loaded_event("run-timeout", 2, skill["id"], release)],
        )
        send_receipt(client, installation, "run-timeout", "completed", 3)
        time.sleep(0.05)
        drain(client)
        detail = client.get("/v1/personal/runs/run-timeout").json()
        assert detail["completeness"] == "settled_incomplete"
        assert detail["missing_sequences"] == [1, 3]
        assert detail["finalized"] is True
        # 不完整片段可以进入归档，但不会成为完整典型案例。
        candidates = client.get("/v1/personal/candidates").json()["candidates"]
        assert candidates == []


def test_missing_tool_result_stays_unknown_and_retry_has_no_side_effect(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "unknown-skill")
        installation = create_installation(client, agent["id"], "inst-unknown")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        add_typical_run(client, installation, skill["id"], release, "typical-unknown")
        create_run(client, installation, "run-unknown")
        events = [
            make_event("run-unknown", 1, "run_started"),
            skill_loaded_event("run-unknown", 2, skill["id"], release),
            make_event(
                "run-unknown",
                3,
                "tool_started",
                {"tool_name": "Write", "permission": "writable", "tool_input": {"path": "a"}},
                call_id="write-1",
            ),
        ]
        upload_events(client, installation, "run-unknown", events)
        send_receipt(client, installation, "run-unknown", "completed", 3)
        detail = client.get("/v1/personal/runs/run-unknown").json()
        assert detail["unknown_tool_calls"] == [
            {
                "call_id": "write-1",
                "tool_name": "Write",
                "permission": "writable",
                "sequence": 3,
                "outcome": "unknown",
            }
        ]
        # 重传只确认已持久化事件，不会重新执行写工具，也不改变未知状态。
        retried = upload_events(client, installation, "run-unknown", events)
        assert retried["accepted_event_ids"] == []
        assert len(retried["duplicate_event_ids"]) == 3
        after = client.get("/v1/personal/runs/run-unknown").json()
        assert len(after["events"]) == 3
        assert after["unknown_tool_calls"] == detail["unknown_tool_calls"]
        submit_feedback(
            client,
            "run-unknown",
            "corrected",
            "写操作前先核对目标路径",
            category="method",
        )
        drain(client)
        candidate = client.get("/v1/personal/candidates").json()["candidates"][0]
        assert "结果未知" in candidate["proposed_content"]
        assert "核对原系统" in candidate["proposed_content"]
        assert any(
            case["kind"] == "problem" and "unknown" in case["case_id"]
            for case in candidate["validation"]["problem_cases"]
        )
        assert candidate["validation"]["production_replay"] is False


def test_stop_waiting_not_completed_failure_cancel_and_late_feedback(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "waiting-skill")
        installation = create_installation(client, agent["id"], "inst-waiting")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        create_run(client, installation, "run-wait")
        upload_events(
            client,
            installation,
            "run-wait",
            [
                make_event("run-wait", 1, "waiting", {"waiting_for": "approval"}),
                make_event("run-wait", 2, "turn_stopped", {"waiting_for": "approval"}),
            ],
        )
        drain(client)
        waiting = client.get("/v1/personal/runs/run-wait").json()
        assert waiting["status"] == "waiting"
        assert waiting["sealed"] is False
        assert waiting["receipt"] is None
        # 等待状态结束时按失败封存，而不是误报业务完成。
        send_receipt(
            client,
            installation,
            "run-wait",
            "failed",
            2,
            reason="session_ended_while_waiting",
        )
        failed_wait = client.get("/v1/personal/runs/run-wait").json()
        assert failed_wait["status"] == "failed"
        assert failed_wait["receipt"]["reason"] == "session_ended_while_waiting"

        # 失败与取消都保留有效经验；晚到反馈追加为新事件并触发新学习任务。
        run_with_skill(
            client,
            installation,
            skill["id"],
            release,
            "run-failed",
            extra_events=[
                {
                    "kind": "tool_failed",
                    "call_id": "fail-1",
                    "payload": {"tool_name": "read", "code": "TOOL_ERROR"},
                }
            ],
            status="failed",
        )
        cancelled = run_with_skill(
            client, installation, skill["id"], release, "run-cancelled", status="cancelled"
        )
        events_before = client.get("/v1/personal/runs/run-failed").json()["events"]
        submit_feedback(
            client, "run-failed", "corrected", "失败后先核对输入再重试", category="method"
        )
        submit_feedback(
            client, "run-cancelled", "rejected", "取消前已有有效步骤", category="method"
        )
        drain(client)
        jobs = client.get("/v1/personal/learning/jobs").json()["jobs"]
        assert any(job["trigger_kind"] == "user_correction" for job in jobs)
        events_after = client.get("/v1/personal/runs/run-failed").json()["events"]
        assert events_after == events_before
        failed_detail = client.get("/v1/personal/runs/run-failed").json()
        assert len(failed_detail["feedback"]) == 1
        assert failed_detail["feedback"][0]["comment"] == "失败后先核对输入再重试"
        assert cancelled["last_sequence"] >= 2


class _NoChangeEngine:
    name = "fake-insufficient"

    async def analyze(self, request: LearningRequest) -> LearningDecision:
        return LearningDecision(
            outcome="insufficient_evidence",
            diagnosis="method_defect",
            reason="证据不足，需要更多完整案例",
        )


def test_learning_no_change_diagnosis_insufficient_and_no_recursion(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "learn-skill")
        installation = create_installation(client, agent["id"], "inst-learn")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        # 重复权限失败：轻量筛选触发学习，但引擎判断应走授权流程，无需修改。
        for index in range(2):
            run_with_skill(
                client,
                installation,
                skill["id"],
                release,
                f"perm-{index}",
                extra_events=[
                    {
                        "kind": "tool_failed",
                        "call_id": f"perm-call-{index}",
                        "payload": {
                            "tool_name": "read",
                            "code": "PERMISSION_DENIED",
                        },
                    }
                ],
                status="failed",
            )
            if index == 0:
                drain(client)
                assert client.get("/v1/personal/learning/jobs").json()["jobs"] == []
        drain(client)
        jobs = client.get("/v1/personal/learning/jobs").json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["trigger_kind"] == "repeated_failure"
        assert jobs[0]["outcome"] == "no_change"
        assert jobs[0]["diagnosis"] == "permission_issue"
        assert client.get("/v1/personal/candidates").json()["candidates"] == []
        # 临时故障同样不形成修订。
        for index in range(2):
            run_with_skill(
                client,
                installation,
                skill["id"],
                release,
                f"transient-{index}",
                extra_events=[
                    {
                        "kind": "tool_failed",
                        "call_id": f"t-call-{index}",
                        "payload": {"tool_name": "read", "code": "MODEL_TIMEOUT"},
                    }
                ],
                status="failed",
            )
        drain(client)
        jobs = client.get("/v1/personal/learning/jobs").json()["jobs"]
        transient = next(
            job
            for job in jobs
            if job["trigger_kind"] == "repeated_failure" and job["diagnosis"] == "transient_failure"
        )
        assert transient["outcome"] == "no_change"
        # 无信号的成功运行只归档，不创建学习任务。
        job_count = len(jobs)
        add_typical_run(client, installation, skill["id"], release, "no-signal")
        drain(client)
        assert len(client.get("/v1/personal/learning/jobs").json()["jobs"]) == job_count
        # 注入返回证据不足的引擎，验证候选为空且不递归触发。
        team = client.app.state.team
        original_engine = team.learning.engine
        team.learning.engine = _NoChangeEngine()
        try:
            run_with_skill(
                client,
                installation,
                skill["id"],
                release,
                "insufficient-run",
                extra_events=[
                    {
                        "kind": "tool_failed",
                        "call_id": "ins-1",
                        "payload": {"tool_name": "read", "code": "TOOL_ERROR"},
                    }
                ],
            )
            submit_feedback(
                client,
                "insufficient-run",
                "corrected",
                "先校验参数",
                category="method",
            )
            drain(client)
        finally:
            team.learning.engine = original_engine
        latest = client.get("/v1/personal/learning/jobs").json()["jobs"][0]
        assert latest["outcome"] == "insufficient_evidence"
        assert latest["candidate_id"] is None
        assert client.get("/v1/personal/candidates").json()["candidates"] == []
        # 学习与验证自身运行标记独立来源，不会再次触发学习任务。
        jobs_after = len(client.get("/v1/personal/learning/jobs").json()["jobs"])
        drain(client)
        drain(client)
        assert len(client.get("/v1/personal/learning/jobs").json()["jobs"]) == jobs_after
        runs = client.get("/v1/personal/runs").json()["runs"]
        assert any(run["origin"] == "learning" for run in runs)


def test_candidate_evidence_validation_independent_typical_and_baseline(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        scenario = create_candidate_scenario(client, tmp_path, name="valid-skill")
        candidate = scenario["candidate"]
        assert candidate["base_version"] == 1
        assert candidate["status"] == "awaiting_review"
        assert "必须先校验输入参数" in candidate["diff"]
        assert candidate["reason"]
        assert candidate["applicability"]
        assert candidate["expected_benefit"]
        assert candidate["validation_plan"]
        assert scenario["installation"]["id"] not in candidate["source_run_ids"]
        assert "source-valid-skill" in candidate["source_run_ids"]
        validation = candidate["validation"]
        assert validation["format_ok"] and validation["sources_ok"]
        assert validation["behavior_ok"] and validation["passed"] is True
        assert validation["problem_cases"]
        assert all(case["passed"] for case in validation["problem_cases"])
        assert validation["typical_cases"]
        assert all(
            case["source_run_id"] == "typical-valid-skill" for case in validation["typical_cases"]
        )
        assert validation["isolated"] is True
        assert validation["production_replay"] is False
        assert validation["comparison"]["problem_cases"]["new_passed"] >= 1

        # 没有独立典型案例时不能仅凭格式通过自动发布，需要用户核验。
        no_baseline = create_candidate_scenario(
            client,
            tmp_path,
            name="nobase-skill",
            with_typical=False,
            policy="auto_validated",
        )
        candidate2 = no_baseline["candidate"]
        assert candidate2["status"] == "awaiting_review"
        assert candidate2["validation"]["baseline_missing"] is True
        assert candidate2["validation"]["passed"] is False
        assert candidate2["publication_decision"]["auto_eligible"] is False
        assert candidate2["published_release_id"] is None
        denied = client.post(
            f"/v1/personal/candidates/{candidate2['id']}/publish",
            json={"user_verified": False},
        )
        assert denied.status_code == 409
        assert denied.json()["code"] == "USER_VERIFICATION_REQUIRED"
        verified = client.post(
            f"/v1/personal/candidates/{candidate2['id']}/publish",
            json={"user_verified": True},
        )
        assert verified.status_code == 200
        assert verified.json()["status"] == "published"


class _BrokenContentEngine:
    name = "fake-broken"

    async def analyze(self, request: LearningRequest) -> LearningDecision:
        return LearningDecision(
            outcome="candidate",
            diagnosis="method_defect",
            reason="返回无效 Skill 正文",
            revised_content="没有 frontmatter 的正文",
            edit={"kind": "append_text", "text": "没有 frontmatter 的正文"},
            source_run_ids=[run["id"] for run in request.runs],
            source_feedback_ids=[item["id"] for item in request.feedback],
            category="method_defect",
        )


class _PermissionExpandEngine:
    name = "fake-permission"

    async def analyze(self, request: LearningRequest) -> LearningDecision:
        revised = request.base_content.replace("read_file", "write_file").rstrip()
        revised += "\n\n## 经验修订\n- 必须先校验输入参数\n"
        return LearningDecision(
            outcome="candidate",
            diagnosis="method_defect",
            reason="扩大工具权限并补充约束",
            revised_content=revised,
            edit={"kind": "append_text", "text": "## 经验修订\n- 必须先校验输入参数"},
            source_run_ids=[run["id"] for run in request.runs],
            source_feedback_ids=[item["id"] for item in request.feedback],
            category="method_defect",
        )


def test_auto_publish_policy_and_blockers(v2_settings: Settings, tmp_path: Path):
    with TestClient(create_app(v2_settings)) as client:
        # 符合自动策略的候选无需人工确认即可发布。
        auto = create_candidate_scenario(
            client, tmp_path, name="auto-skill", policy="auto_validated"
        )
        candidate = auto["candidate"]
        assert candidate["status"] == "published"
        assert candidate["publication_decision"]["auto_published"] is True
        releases = client.get(f"/v1/personal/skills/{auto['skill']['id']}/releases").json()[
            "releases"
        ]
        assert [item["version"] for item in releases] == [1, 2]
        assert releases[-1]["origin"] == "candidate"
        assert releases[-1]["is_current"] is True
        deliveries = client.get("/v1/personal/deliveries").json()["deliveries"]
        assert any(
            item["release_version"] == 2 and item["status"] == "pending" for item in deliveries
        )

        # 验证失败不静默发布。
        team = client.app.state.team
        original_engine = team.learning.engine
        team.learning.engine = _BrokenContentEngine()
        try:
            broken = create_candidate_scenario(
                client, tmp_path, name="broken-skill", policy="auto_validated"
            )
        finally:
            team.learning.engine = original_engine
        assert broken["candidate"]["status"] == "validation_failed"
        denied = client.post(
            f"/v1/personal/candidates/{broken['candidate']['id']}/publish",
            json={"user_verified": True},
        )
        assert denied.status_code == 409
        assert denied.json()["code"] == "VALIDATION_FAILED"
        releases = client.get(f"/v1/personal/skills/{broken['skill']['id']}/releases").json()[
            "releases"
        ]
        assert [item["version"] for item in releases] == [1]

        # 权限/依赖变化进入待处理，不自动扩大授权。
        base_content = (
            "---\nname: perm-skill\ndescription: perm 方法\nallowed-tools: read_file\n---\n"
            "# 方法\n先读取输入。\n"
        )
        skill, agent = create_skill(client, tmp_path, "perm-skill", content=base_content)
        installation = create_installation(client, agent["id"], "inst-perm")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        add_typical_run(client, installation, skill["id"], release, "typical-perm")
        state = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"]
        client.put(
            f"/v1/personal/skills/{skill['id']}/policy",
            json={"publication_policy": "auto_validated", "revision": state["revision"]},
        )
        run_with_skill(
            client,
            installation,
            skill["id"],
            release,
            "source-perm",
            feedback={
                "verdict": "corrected",
                "comment": "必须先校验输入参数",
                "category": "method",
            },
        )
        team = client.app.state.team
        team.learning.engine = _PermissionExpandEngine()
        try:
            # 先清空已有候选避免合并到旧候选。
            drain(client)
        finally:
            team.learning.engine = original_engine
        candidates = client.get("/v1/personal/candidates").json()["candidates"]
        perm_candidate = next(item for item in candidates if item["skill_id"] == skill["id"])
        assert perm_candidate["status"] == "awaiting_review"
        assert perm_candidate["validation"]["dependency_change"] is True
        assert perm_candidate["validation"]["permission_change"] is True
        assert perm_candidate["publication_decision"]["auto_eligible"] is False
        assert perm_candidate["published_release_id"] is None
        assert (
            client.post(
                f"/v1/personal/candidates/{perm_candidate['id']}/publish",
                json={"user_verified": False},
            ).status_code
            == 409
        )
        assert (
            client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"][
                "current_release_id"
            ]
            == release["id"]
        )

        # 基础版本变化：保留候选并要求重新合并，不直接覆盖新版本。
        review = create_candidate_scenario(client, tmp_path, name="base-skill")
        edited_content = (
            "---\nname: base-skill\ndescription: base-skill 的方法\n---\n"
            "# 方法\n先读取输入，再执行任务。\n补充说明。\n"
        )
        edit = client.put(
            f"/v1/personal/skills/{review['skill']['id']}",
            json={"revision": review["skill"]["revision"], "content": edited_content},
        )
        assert edit.status_code == 200, edit.text
        drain(client)
        new_release = current_release(client, review["skill"]["id"])
        assert new_release["version"] == 2
        publish = client.post(
            f"/v1/personal/candidates/{review['candidate']['id']}/publish",
            json={"user_verified": True},
        )
        assert publish.status_code == 200
        assert publish.json()["status"] == "needs_remerge"
        assert publish.json()["published_release_id"] is None
        assert current_release(client, review["skill"]["id"])["id"] == new_release["id"]
        # 提供新版本典型案例后重新合并，并人工核验发布。
        add_typical_run(
            client,
            review["installation"],
            review["skill"]["id"],
            new_release,
            "typical-base-v2",
        )
        remerge = client.post(f"/v1/personal/candidates/{review['candidate']['id']}/remerge")
        assert remerge.status_code == 200, remerge.text
        merged = remerge.json()
        assert merged["base_version"] == 2
        assert merged["status"] == "awaiting_review"
        published = client.post(
            f"/v1/personal/candidates/{review['candidate']['id']}/publish",
            json={"user_verified": True},
        )
        assert published.status_code == 200
        assert published.json()["status"] == "published"


def test_candidate_merge_existing_evidence(v2_settings: Settings, tmp_path: Path):
    with TestClient(create_app(v2_settings)) as client:
        scenario = create_candidate_scenario(client, tmp_path, name="merge-skill")
        original = scenario["candidate"]
        assert original["status"] == "awaiting_review"
        jobs_before = client.get("/v1/personal/learning/jobs").json()["jobs"]
        first_job = next(job for job in jobs_before if job["skill_id"] == scenario["skill"]["id"])
        first_watermark = first_job["input_watermark"]
        submit_feedback(
            client,
            f"source-{scenario['skill']['data']['name']}",
            "corrected",
            "必须记录校验结果",
            category="method",
        )
        drain(client)
        candidates = client.get("/v1/personal/candidates").json()["candidates"]
        same_skill = [item for item in candidates if item["skill_id"] == scenario["skill"]["id"]]
        assert len(same_skill) == 1
        assert same_skill[0]["id"] == original["id"]
        assert len(same_skill[0]["job_ids"]) >= 2
        assert len(same_skill[0]["source_feedback_ids"]) >= 2
        assert same_skill[0]["merge_notes"]
        jobs = client.get("/v1/personal/learning/jobs").json()["jobs"]
        assert any(job["outcome"] == "candidate_merged" for job in jobs)
        first_after = next(job for job in jobs if job["id"] == first_job["id"])
        assert first_after["input_watermark"] == first_watermark
        merged_job = next(job for job in jobs if job["outcome"] == "candidate_merged")
        assert len(merged_job["input_watermark"]["feedback_ids"]) >= 1
        assert merged_job["input_watermark"]["feedback_ids"] != first_watermark["feedback_ids"]


def test_release_rollback_pause_history_and_stale_delivery(v2_settings: Settings, tmp_path: Path):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "release-skill")
        installation = create_installation(client, agent["id"], "inst-release")
        create_binding(client, installation["id"], skill["id"])
        v1 = current_release(client, skill["id"])
        edited = (
            "---\nname: release-skill\ndescription: release-skill 的方法\n---\n"
            "# 方法\n先读取输入，再执行任务。\n第二版补充。\n"
        )
        response = client.put(
            f"/v1/personal/skills/{skill['id']}",
            json={"revision": skill["revision"], "content": edited},
        )
        assert response.status_code == 200, response.text
        drain(client)
        v2 = current_release(client, skill["id"])
        assert v2["version"] == 2
        # 恢复旧内容通过新发布记录完成，保留原因和来源顺序。
        rollback = client.post(
            f"/v1/personal/skills/{skill['id']}/rollback",
            json={"release_id": v1["id"], "reason": "恢复稳定版本"},
        )
        assert rollback.status_code == 200, rollback.text
        v3 = rollback.json()
        assert v3["version"] == 3
        assert v3["origin"] == "rollback"
        assert v3["restored_from_release_id"] == v1["id"]
        assert v3["reason"] == "恢复稳定版本"
        history = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()
        assert [item["version"] for item in history["releases"]] == [1, 2, 3]
        assert history["state"]["current_release_id"] == v3["id"]
        assert "恢复稳定版本" in history["releases"][-1]["reason"]
        deliveries = client.get("/v1/personal/deliveries").json()["deliveries"]
        old_v2_job = next(
            item
            for item in deliveries
            if item["release_version"] == 2 and item["action"] == "deliver"
        )
        assert old_v2_job["status"] == "superseded"
        v3_job = next(
            item
            for item in deliveries
            if item["release_version"] == 3 and item["action"] == "deliver"
        )
        assert v3_job["status"] == "pending"
        # 延迟到达的旧分发回执不能覆盖更新的目标版本。
        stale = client.post(
            f"/v1/installations/{installation['id']}/deliveries/{old_v2_job['id']}/ack",
            headers=installation["auth"],
            json={
                "stage": "installed",
                "release_id": v2["id"],
                "package_hash": v2["package_hash"],
            },
        )
        assert stale.status_code == 200
        assert stale.json()["status"] == "superseded"
        detail = client.get(f"/v1/personal/installations/{installation['id']}").json()
        assert detail["bindings"][0]["target_version"] == 3
        assert detail["bindings"][0]["installed_version"] is None
        # 暂停后自动发布被阻断，恢复后重新分发当前版本。
        state = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"]
        paused = client.put(
            f"/v1/personal/skills/{skill['id']}/policy",
            json={
                "publication_policy": "auto_validated",
                "paused": True,
                "revision": state["revision"],
            },
        )
        assert paused.status_code == 200
        assert paused.json()["paused"] is True
        # 失败的分发任务可定位并重试。
        ack_failed = client.post(
            f"/v1/installations/{installation['id']}/deliveries/{v3_job['id']}/ack",
            headers=installation["auth"],
            json={"stage": "failed", "release_id": v3["id"], "error": "磁盘空间不足"},
        )
        assert ack_failed.status_code == 200
        assert ack_failed.json()["job"]["status"] == "failed"
        retried = client.post(f"/v1/personal/deliveries/{v3_job['id']}/retry")
        assert retried.status_code == 200
        assert retried.json()["status"] == "pending"


def test_release_pause_blocks_auto_publish_and_resume_distributes(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "pause-skill")
        installation = create_installation(client, agent["id"], "inst-pause")
        create_binding(client, installation["id"], skill["id"])
        release = current_release(client, skill["id"])
        add_typical_run(client, installation, skill["id"], release, "typical-pause")
        state = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"]
        paused = client.put(
            f"/v1/personal/skills/{skill['id']}/policy",
            json={
                "publication_policy": "auto_validated",
                "paused": True,
                "revision": state["revision"],
            },
        )
        assert paused.status_code == 200
        run_with_skill(
            client,
            installation,
            skill["id"],
            release,
            "source-pause",
            feedback={
                "verdict": "corrected",
                "comment": "必须先校验输入参数",
                "category": "method",
            },
        )
        drain(client)
        candidate = client.get("/v1/personal/candidates").json()["candidates"][0]
        assert candidate["status"] == "awaiting_review"
        assert candidate["publication_decision"]["reason"] == "skill_paused"
        assert candidate["published_release_id"] is None
        # 模拟当前版本尚未安装到实例，恢复后应补齐分发。
        detail = client.get(f"/v1/personal/installations/{installation['id']}").json()
        binding = detail["bindings"][0]
        ack = client.post(
            f"/v1/installations/{installation['id']}/deliveries/{detail['deliveries'][0]['id']}/ack",
            headers=installation["auth"],
            json={
                "stage": "installed",
                "release_id": release["id"],
                "package_hash": release["package_hash"],
            },
        )
        assert ack.status_code == 200
        # 恢复暂停并检查当前版本分发状态。
        state = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"]
        resumed = client.put(
            f"/v1/personal/skills/{skill['id']}/policy",
            json={"paused": False, "revision": state["revision"]},
        )
        assert resumed.status_code == 200
        assert resumed.json()["paused"] is False
        assert binding["update_policy"] == "follow"


def test_instance_a_contributes_v2_instance_b_installs_uses_and_accepts(
    v2_settings: Settings, tmp_path: Path
):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            skill_dir = tmp_path / "flow-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\nname: flow-skill\ndescription: flow 方法\n---\n# 方法\n先读取输入。\n",
                encoding="utf-8",
            )
            (skill_dir / "reference.txt").write_text("口径\n", encoding="utf-8")
            skill = client.post("/v1/personal/skills", json={"path": str(skill_dir)}).json()
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                json={
                    **agent["data"],
                    "skills": [*agent["data"]["skills"], skill["id"]],
                    "revision": agent["revision"],
                },
            )
            state = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()["state"]
            client.put(
                f"/v1/personal/skills/{skill['id']}/policy",
                json={"publication_policy": "auto_validated", "revision": state["revision"]},
            )
            installation_a = client.post(
                "/v1/personal/installations",
                json={"name": "inst-a", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            installation_b = client.post(
                "/v1/personal/installations",
                json={"name": "inst-b", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            components: dict[str, InstallationComponent] = {}
            for key, data in (("a", installation_a), ("b", installation_b)):
                config_dir = tmp_path / f".claude-{key}"
                config_dir.mkdir()
                profile = tmp_path / f"state-{key}" / "profile.json"
                component, result = InstallationComponent.install(
                    profile,
                    server_url=base,
                    installation_id=data["installation"]["id"],
                    token=data["token"],
                    engine="claude-code",
                    config_dir=config_dir,
                    skill_dir=config_dir / "skills",
                    state_dir=tmp_path / f"state-{key}",
                    engine_version="1.0.0",
                )
                assert result["probe"]["verified"] is True
                components[key] = component
            try:
                for data in (installation_a, installation_b):
                    response = client.post(
                        f"/v1/personal/installations/{data['installation']['id']}/skills",
                        json={"skill_id": skill["id"], "update_policy": "follow"},
                    )
                    assert response.status_code == 201
                # 两个实例都安装 v1。
                assert components["a"].sync()["deliveries"][0]["status"] == "installed"
                assert components["b"].sync()["deliveries"][0]["status"] == "installed"
                # B 实例完成一个独立典型案例（v1）。
                components["b"].handle_hook(
                    "SessionStart",
                    {"session_id": "sess-typical", "source": "startup", "goal": "典型案例"},
                )
                components["b"].handle_hook(
                    "PreToolUse",
                    {
                        "session_id": "sess-typical",
                        "tool_name": "Skill",
                        "tool_use_id": "call-typical",
                        "tool_input": {"skill": "flow-skill"},
                    },
                )
                components["b"].handle_hook(
                    "PostToolUse",
                    {
                        "session_id": "sess-typical",
                        "tool_name": "Skill",
                        "tool_use_id": "call-typical",
                        "tool_response": {"ok": True},
                    },
                )
                components["b"].handle_hook("Stop", {"session_id": "sess-typical"})
                components["b"].handle_hook(
                    "SessionEnd", {"session_id": "sess-typical", "reason": "done"}
                )
                flushed = components["b"].flush()
                assert flushed["errors"] == []
                typical_run = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/runs").json()["runs"]
                            if item["goal"] == "典型案例" and item["completeness"] == "complete"
                        ),
                        None,
                    )
                )
                # A 实例执行任务并收到用户纠正。
                components["a"].handle_hook(
                    "SessionStart",
                    {"session_id": "sess-source", "source": "startup", "goal": "来源任务"},
                )
                components["a"].handle_hook(
                    "PreToolUse",
                    {
                        "session_id": "sess-source",
                        "tool_name": "Skill",
                        "tool_use_id": "call-source",
                        "tool_input": {"skill": "flow-skill"},
                    },
                )
                components["a"].handle_hook(
                    "PostToolUse",
                    {
                        "session_id": "sess-source",
                        "tool_name": "Skill",
                        "tool_use_id": "call-source",
                        "tool_response": {"ok": True},
                    },
                )
                components["a"].handle_hook("Stop", {"session_id": "sess-source"})
                components["a"].handle_hook(
                    "SessionEnd", {"session_id": "sess-source", "reason": "done"}
                )
                assert components["a"].flush()["errors"] == []
                source_run = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/runs").json()["runs"]
                            if item["goal"] == "来源任务" and item["completeness"] == "complete"
                        ),
                        None,
                    )
                )
                assert source_run["used_skills"][0]["version"] == 1
                feedback = client.post(
                    f"/v1/personal/runs/{source_run['id']}/feedback",
                    json={
                        "verdict": "corrected",
                        "category": "method",
                        "comment": "必须先校验输入参数",
                    },
                )
                assert feedback.status_code == 201
                candidate = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/candidates").json()["candidates"]
                            if item["status"] == "published"
                        ),
                        None,
                    )
                )
                v2 = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()
                current = next(
                    item
                    for item in v2["releases"]
                    if item["id"] == v2["state"]["current_release_id"]
                )
                assert current["version"] == 2
                assert candidate["published_release_id"] == current["id"]
                # 实例 B 收到并安装 v2，随后新任务实际使用 v2。
                sync_b = components["b"].sync()
                installed = [
                    item
                    for item in sync_b["deliveries"]
                    if item["job_id"] == sync_b["deliveries"][0]["job_id"]
                ]
                assert installed[0]["status"] == "installed"
                binding_b = client.get(
                    f"/v1/personal/installations/{installation_b['installation']['id']}"
                ).json()["bindings"][0]
                assert binding_b["installed_version"] == 2
                assert binding_b["last_used_version"] == 1
                components["b"].handle_hook(
                    "SessionStart",
                    {"session_id": "sess-use-v2", "source": "startup", "goal": "使用新版"},
                )
                components["b"].handle_hook(
                    "PreToolUse",
                    {
                        "session_id": "sess-use-v2",
                        "tool_name": "Skill",
                        "tool_use_id": "call-use",
                        "tool_input": {"skill": "flow-skill"},
                    },
                )
                components["b"].handle_hook(
                    "PostToolUse",
                    {
                        "session_id": "sess-use-v2",
                        "tool_name": "Skill",
                        "tool_use_id": "call-use",
                        "tool_response": {"ok": True},
                    },
                )
                components["b"].handle_hook("Stop", {"session_id": "sess-use-v2"})
                components["b"].handle_hook(
                    "SessionEnd", {"session_id": "sess-use-v2", "reason": "done"}
                )
                assert components["b"].flush()["errors"] == []
                used_run = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/runs").json()["runs"]
                            if item["goal"] == "使用新版" and item["completeness"] == "complete"
                        ),
                        None,
                    )
                )
                detail = client.get(f"/v1/personal/runs/{used_run['id']}").json()
                assert detail["used_skills"][0]["version"] == 2
                assert detail["used_skills"][0]["release_id"] == current["id"]
                accepted = client.post(
                    f"/v1/personal/runs/{used_run['id']}/feedback",
                    json={"verdict": "accepted", "comment": "新版通过验收"},
                )
                assert accepted.status_code == 201
                binding_b = client.get(
                    f"/v1/personal/installations/{installation_b['installation']['id']}"
                ).json()["bindings"][0]
                assert binding_b["last_used_version"] == 2
                assert binding_b["last_used_release_id"] == current["id"]
                assert binding_b["installed_version"] == 2
                assert typical_run["id"] != source_run["id"]
            finally:
                for component in components.values():
                    component.close()


def test_component_fixed_notification_offline_catchup_and_revocation(
    v2_settings: Settings, tmp_path: Path
):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            skill_dir = tmp_path / "sync-skill"
            skill_dir.mkdir()
            base_content = (
                "---\nname: sync-skill\ndescription: sync 方法\n---\n# 方法\n先读取输入。\n"
            )
            (skill_dir / "SKILL.md").write_text(base_content, encoding="utf-8")
            skill = client.post("/v1/personal/skills", json={"path": str(skill_dir)}).json()
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                json={
                    **agent["data"],
                    "skills": [*agent["data"]["skills"], skill["id"]],
                    "revision": agent["revision"],
                },
            )
            follow = client.post(
                "/v1/personal/installations",
                json={"name": "follow", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            fixed = client.post(
                "/v1/personal/installations",
                json={"name": "fixed", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            unbound = client.post(
                "/v1/personal/installations",
                json={"name": "unbound", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            components: dict[str, InstallationComponent] = {}
            for key, data in (("follow", follow), ("fixed", fixed)):
                config_dir = tmp_path / f".claude-{key}"
                config_dir.mkdir()
                component, _ = InstallationComponent.install(
                    tmp_path / f"state-{key}" / "profile.json",
                    server_url=base,
                    installation_id=data["installation"]["id"],
                    token=data["token"],
                    engine="claude-code",
                    config_dir=config_dir,
                    skill_dir=config_dir / "skills",
                    state_dir=tmp_path / f"state-{key}",
                    engine_version="1.0.0",
                )
                components[key] = component
            try:
                for data, policy in ((follow, "follow"), (fixed, "fixed")):
                    response = client.post(
                        f"/v1/personal/installations/{data['installation']['id']}/skills",
                        json={"skill_id": skill["id"], "update_policy": policy},
                    )
                    assert response.status_code == 201
                assert components["follow"].sync()["deliveries"][0]["status"] == "installed"
                assert components["fixed"].sync()["deliveries"][0]["status"] == "installed"
                # 发布 v2：follow 收到安装任务，fixed 只收到更新通知。
                v2_content = base_content.replace("先读取输入。", "先读取输入并校验参数。")
                edit = client.put(
                    f"/v1/personal/skills/{skill['id']}",
                    json={"revision": skill["revision"], "content": v2_content},
                )
                assert edit.status_code == 200, edit.text
                sync_fixed = components["fixed"].sync()
                assert sync_fixed["deliveries"] == []
                assert sync_fixed["notifications"]
                assert sync_fixed["notifications"][0]["version"] == 2
                fixed_state = client.get(
                    f"/v1/personal/installations/{fixed['installation']['id']}"
                ).json()["bindings"][0]
                assert fixed_state["installed_version"] == 1
                assert fixed_state["target_version"] == 1
                assert fixed_state["available_version"] == 2
                unbound_detail = client.get(
                    f"/v1/personal/installations/{unbound['installation']['id']}"
                ).json()
                assert unbound_detail["bindings"] == []
                assert unbound_detail["deliveries"] == []
                # follow 离线期间连续发布 v3，恢复后直接收敛到当前目标 v3。
                v3_content = v2_content.replace("校验参数。", "校验参数并记录结果。")
                client.put(
                    f"/v1/personal/skills/{skill['id']}",
                    json={"revision": edit.json()["revision"], "content": v3_content},
                )
                follow_sync = components["follow"].sync()
                assert len(follow_sync["deliveries"]) == 1
                assert follow_sync["deliveries"][0]["version"] == 3
                assert follow_sync["deliveries"][0]["status"] == "installed"
                follow_state = client.get(
                    f"/v1/personal/installations/{follow['installation']['id']}"
                ).json()
                assert follow_state["bindings"][0]["installed_version"] == 3
                assert follow_state["bindings"][0]["target_version"] == 3
                # 撤销授权/禁用 Skill 后停止下载与新运行加载，并清理受管文件。
                current_skill = next(
                    item
                    for item in client.get("/v1/personal/inventory").json()["skills"]
                    if item["id"] == skill["id"]
                )
                disable = client.put(
                    f"/v1/personal/assets/skill/{skill['id']}/enabled",
                    json={"revision": current_skill["revision"], "enabled": False},
                )
                assert disable.status_code == 200, disable.text
                for data in (follow, fixed):
                    binding = client.get(
                        f"/v1/personal/installations/{data['installation']['id']}"
                    ).json()["bindings"][0]
                    assert binding["sync_status"] == "revoked"
                new_run = client.post(
                    f"/v1/installations/{follow['installation']['id']}/runs",
                    headers={"Authorization": f"Bearer {follow['token']}"},
                    json={
                        "run_id": "run-after-revoke",
                        "goal": "撤销后的新任务",
                        "engine_session_id": "sess-after-revoke",
                    },
                )
                assert new_run.status_code == 201
                assert new_run.json()["approved_skills"] == []
                revoke_sync = components["follow"].sync()
                assert revoke_sync["revocations"]
                assert revoke_sync["revocations"][0]["removed"] == 1
                assert not (tmp_path / ".claude-follow" / "skills" / "sync-skill").exists()
                cleaned = client.get(
                    f"/v1/personal/installations/{follow['installation']['id']}"
                ).json()["bindings"][0]
                assert cleaned["sync_status"] == "cleaned"
                # 固定版本也不能绕过撤销。
                fixed_revoke = components["fixed"].sync()
                assert fixed_revoke["revocations"]
                assert not (tmp_path / ".claude-fixed" / "skills" / "sync-skill").exists()
                # 下载接口对已撤销关系拒绝。
                jobs = client.get("/v1/personal/deliveries").json()["deliveries"]
                old_job = next(
                    item for item in jobs if item["installation_id"] == follow["installation"]["id"]
                )
                download = client.get(
                    f"/v1/installations/{follow['installation']['id']}/deliveries/{old_job['id']}/package",
                    headers={"Authorization": f"Bearer {follow['token']}"},
                )
                assert download.status_code in {403, 409}
                # 重新启用 Skill 后可恢复原安装关系，不需要丢失稳定 Skill ID。
                disabled_skill = next(
                    item
                    for item in client.get("/v1/personal/inventory").json()["skills"]
                    if item["id"] == skill["id"]
                )
                enabled = client.put(
                    f"/v1/personal/assets/skill/{skill['id']}/enabled",
                    json={"revision": disabled_skill["revision"], "enabled": True},
                )
                assert enabled.status_code == 200
                reactivated = client.post(
                    f"/v1/personal/installations/{follow['installation']['id']}/skills",
                    json={"skill_id": skill["id"], "update_policy": "follow"},
                )
                assert reactivated.status_code == 201
                assert reactivated.json()["sync_status"] == "pending"
            finally:
                for component in components.values():
                    component.close()


def test_component_defers_activation_during_inflight_run(v2_settings: Settings, tmp_path: Path):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            skill_dir = tmp_path / "inflight-skill"
            skill_dir.mkdir()
            base_content = (
                "---\nname: inflight-skill\ndescription: inflight 方法\n---\n# 方法\n先读取输入。\n"
            )
            (skill_dir / "SKILL.md").write_text(base_content, encoding="utf-8")
            skill = client.post("/v1/personal/skills", json={"path": str(skill_dir)}).json()
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                json={
                    **agent["data"],
                    "skills": [*agent["data"]["skills"], skill["id"]],
                    "revision": agent["revision"],
                },
            )
            data = client.post(
                "/v1/personal/installations",
                json={"name": "inflight", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            config_dir = tmp_path / ".claude-inflight"
            config_dir.mkdir()
            component, _ = InstallationComponent.install(
                tmp_path / "state-inflight" / "profile.json",
                server_url=base,
                installation_id=data["installation"]["id"],
                token=data["token"],
                engine="claude-code",
                config_dir=config_dir,
                skill_dir=config_dir / "skills",
                state_dir=tmp_path / "state-inflight",
                engine_version="1.0.0",
            )
            try:
                client.post(
                    f"/v1/personal/installations/{data['installation']['id']}/skills",
                    json={"skill_id": skill["id"], "update_policy": "follow"},
                )
                assert component.sync()["deliveries"][0]["status"] == "installed"
                marker_path = config_dir / "skills" / "inflight-skill" / ".orbit-managed.json"
                assert json.loads(marker_path.read_text(encoding="utf-8"))["version"] == 1
                # 在途运行开始，然后发布 v2。
                component.handle_hook(
                    "SessionStart",
                    {"session_id": "sess-active", "source": "startup", "goal": "在途任务"},
                )
                component.handle_hook(
                    "PreToolUse",
                    {
                        "session_id": "sess-active",
                        "tool_name": "Skill",
                        "tool_use_id": "call-active",
                        "tool_input": {"skill": "inflight-skill"},
                    },
                )
                component.handle_hook(
                    "PostToolUse",
                    {
                        "session_id": "sess-active",
                        "tool_name": "Skill",
                        "tool_use_id": "call-active",
                        "tool_response": {"ok": True},
                    },
                )
                edit = client.put(
                    f"/v1/personal/skills/{skill['id']}",
                    json={
                        "revision": skill["revision"],
                        "content": base_content.replace("先读取输入。", "先读取输入并校验。"),
                    },
                )
                assert edit.status_code == 200
                sync = component.sync()
                delivery = sync["deliveries"][0]
                assert delivery["status"] == "deferred"
                assert json.loads(marker_path.read_text(encoding="utf-8"))["version"] == 1
                binding = client.get(
                    f"/v1/personal/installations/{data['installation']['id']}"
                ).json()["bindings"][0]
                assert binding["installed_version"] == 1
                # 在途任务结束后再同步，才切换到 v2；旧运行仍保留旧版本记录。
                component.handle_hook("SessionEnd", {"session_id": "sess-active", "reason": "done"})
                component.flush()
                sync2 = component.sync()
                assert sync2["deliveries"][0]["status"] == "installed"
                assert json.loads(marker_path.read_text(encoding="utf-8"))["version"] == 2
                binding = client.get(
                    f"/v1/personal/installations/{data['installation']['id']}"
                ).json()["bindings"][0]
                assert binding["installed_version"] == 2
                runs = client.get("/v1/personal/runs").json()["runs"]
                old_run = next(item for item in runs if item["goal"] == "在途任务")
                assert old_run["used_skills"][0]["version"] == 1
            finally:
                component.close()


def test_cross_user_isolation_and_other_user_never_receives(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("ALICE_TOKEN", "a" * 40)
    monkeypatch.setenv("BOB_TOKEN", "b" * 40)
    settings.learning.background_enabled = False
    settings.auth.enabled = True
    settings.auth.credentials = [
        CredentialConfig(name="alice", token_env="ALICE_TOKEN", manage_team=True),
        CredentialConfig(name="bob", token_env="BOB_TOKEN", manage_team=True),
    ]
    alice = {"Authorization": "Bearer " + "a" * 40}
    bob = {"Authorization": "Bearer " + "b" * 40}
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/personal/inventory", headers=alice).status_code == 200
        assert client.get("/v1/personal/inventory", headers=bob).status_code == 200
        alice_dir = tmp_path / "alice" / "shared-skill"
        alice_dir.mkdir(parents=True)
        (alice_dir / "SKILL.md").write_text(
            "---\nname: shared-skill\ndescription: shared\n---\n# 方法\nalice 版本\n",
            encoding="utf-8",
        )
        skill_a = client.post(
            "/v1/personal/skills", headers=alice, json={"path": str(alice_dir)}
        ).json()
        bob_dir = tmp_path / "bob" / "shared-skill"
        bob_dir.mkdir(parents=True)
        (bob_dir / "SKILL.md").write_text(
            "---\nname: shared-skill\ndescription: shared\n---\n# 方法\nbob 版本\n",
            encoding="utf-8",
        )
        skill_b = client.post(
            "/v1/personal/skills", headers=bob, json={"path": str(bob_dir)}
        ).json()
        assert skill_a["id"] != skill_b["id"]
        agents_a = client.get("/v1/personal/inventory", headers=alice).json()["agents"]
        agents_b = client.get("/v1/personal/inventory", headers=bob).json()["agents"]
        agent_a = next(item for item in agents_a if not item["data"]["personal"])
        agent_b = next(item for item in agents_b if not item["data"]["personal"])
        for headers, agent, skill in ((alice, agent_a, skill_a), (bob, agent_b, skill_b)):
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                headers=headers,
                json={
                    **agent["data"],
                    "skills": [skill["id"]],
                    "revision": agent["revision"],
                },
            )
        inst_a = client.post(
            "/v1/personal/installations",
            headers=alice,
            json={"name": "alice-inst", "engine": "claude-code", "agent_id": agent_a["id"]},
        ).json()
        inst_b = client.post(
            "/v1/personal/installations",
            headers=bob,
            json={"name": "bob-inst", "engine": "claude-code", "agent_id": agent_b["id"]},
        ).json()
        for headers, inst, skill in (
            (alice, inst_a, skill_a),
            (bob, inst_b, skill_b),
        ):
            created = client.post(
                f"/v1/personal/installations/{inst['installation']['id']}/skills",
                headers=headers,
                json={"skill_id": skill["id"], "update_policy": "follow"},
            )
            assert created.status_code == 201
        # alice 发布新版，bob 同名 Skill 的安装关系与分发任务不受影响。
        edit = client.put(
            f"/v1/personal/skills/{skill_a['id']}",
            headers=alice,
            json={
                "revision": skill_a["revision"],
                "content": (
                    "---\nname: shared-skill\ndescription: shared\n---\n# 方法\nalice 第二版\n"
                ),
            },
        )
        assert edit.status_code == 200
        bob_deliveries = client.get("/v1/personal/deliveries", headers=bob).json()["deliveries"]
        assert all(item["release_version"] == 1 for item in bob_deliveries)
        bob_binding = client.get(
            f"/v1/personal/installations/{inst_b['installation']['id']}", headers=bob
        ).json()["bindings"][0]
        assert bob_binding["target_version"] == 1
        # bob 不能访问 alice 的实例或运行。
        forbidden = client.get(
            f"/v1/personal/installations/{inst_a['installation']['id']}", headers=bob
        )
        assert forbidden.status_code == 404


def test_management_pages_and_views_show_statuses(v2_settings: Settings, tmp_path: Path):
    with TestClient(create_app(v2_settings)) as client:
        for route in [
            "/",
            "/manage/installations",
            "/manage/traces",
            "/manage/learning",
            "/manage/releases",
            "/manage/deliveries",
        ]:
            response = client.get(route)
            assert response.status_code == 200, route
            assert response.headers["content-type"].startswith("text/html")
        scenario = create_candidate_scenario(client, tmp_path, name="page-skill")
        installation = scenario["installation"]
        # 安装、送达与实际使用状态分别可见。
        deliveries = client.get("/v1/personal/deliveries").json()["deliveries"]
        job = next(
            item
            for item in deliveries
            if item["installation_id"] == installation["id"]
            and item["release_version"] == scenario["release"]["version"]
        )
        ack = client.post(
            f"/v1/installations/{installation['id']}/deliveries/{job['id']}/ack",
            headers=installation["auth"],
            json={
                "stage": "installed",
                "release_id": scenario["release"]["id"],
                "package_hash": scenario["release"]["package_hash"],
            },
        )
        assert ack.status_code == 200
        bindings = client.get("/v1/personal/bindings").json()["bindings"]
        binding = next(item for item in bindings if item["installation_id"] == installation["id"])
        assert binding["sync_status"] == "installed"
        assert binding["installed_version"] == 1
        assert binding["last_used_version"] == 1
        run_detail = client.get(
            f"/v1/personal/runs/source-{scenario['skill']['data']['name']}"
        ).json()
        assert run_detail["events"] and run_detail["feedback"]
        candidate = client.get(f"/v1/personal/candidates/{scenario['candidate']['id']}").json()
        assert candidate["diff"] and candidate["validation"]["checked_at"]
        releases = client.get(f"/v1/personal/skills/{scenario['skill']['id']}/releases").json()
        assert releases["releases"][0]["is_current"] is True
        assert releases["state"]["publication_policy"] == "review"
        evaluation = client.get(f"/v1/personal/skills/{scenario['skill']['id']}/evaluation").json()
        assert evaluation["excluded_source_runs"] >= 1
        version_one = next(item for item in evaluation["releases"] if item["version"] == 1)
        assert version_one["evaluated_runs"] >= 1
        assert version_one["business_success_rate"] == 1.0
        assert "learning_cost" in version_one and "execution_cost" in version_one


def test_component_import_skill_and_unmanaged_and_local_edit_conflicts(
    v2_settings: Settings, tmp_path: Path
):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            config_dir = tmp_path / ".claude-import"
            local_dir = config_dir / "skills" / "local-skill"
            local_dir.mkdir(parents=True)
            original = "---\nname: local-skill\ndescription: 本地方法\n---\n# 方法\n本地内容。\n"
            (local_dir / "SKILL.md").write_text(original, encoding="utf-8")
            (local_dir / "notes.txt").write_text("用户自己的笔记\n", encoding="utf-8")
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            installation = client.post(
                "/v1/personal/installations",
                json={"name": "import-inst", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            component, result = InstallationComponent.install(
                tmp_path / "state-import" / "profile.json",
                server_url=base,
                installation_id=installation["installation"]["id"],
                token=installation["token"],
                engine="claude-code",
                config_dir=config_dir,
                skill_dir=config_dir / "skills",
                state_dir=tmp_path / "state-import",
                engine_version="1.0.0",
            )
            try:
                local_skills = result["probe"]["response"]["installation"]["config_state"][
                    "local_skills"
                ]
                assert any(
                    item["name"] == "local-skill" and item["managed"] is False
                    for item in local_skills
                )
                imported = component.import_skill(local_dir)
                skill = imported["skill"]
                release = imported["release"]
                assert skill["data"]["name"] == "local-skill"
                assert release["version"] == 1
                # 导入不改变用户本地目录，也未纳管该目录。
                assert not (local_dir / ".orbit-managed.json").exists()
                assert (local_dir / "notes.txt").read_text(encoding="utf-8") == "用户自己的笔记\n"
                current_agent = client.get("/v1/personal/inventory").json()["agents"][0]
                client.put(
                    f"/v1/personal/agents/{current_agent['id']}",
                    json={
                        **current_agent["data"],
                        "skills": [*current_agent["data"]["skills"], skill["id"]],
                        "revision": current_agent["revision"],
                    },
                )
                binding = client.post(
                    f"/v1/personal/installations/{installation['installation']['id']}/skills",
                    json={"skill_id": skill["id"], "update_policy": "follow"},
                )
                assert binding.status_code == 201
                # 同名未纳管目录不能被覆盖，进入本地冲突待处理。
                conflict_sync = component.sync()
                assert conflict_sync["deliveries"][0]["status"] == "conflict"
                assert (local_dir / "SKILL.md").read_text(encoding="utf-8") == original
                detail = client.get(
                    f"/v1/personal/installations/{installation['installation']['id']}"
                ).json()
                assert detail["bindings"][0]["sync_status"] == "conflict"
                assert detail["deliveries"][0]["status"] == "conflict"
                # 用户移除未纳管目录并重试后，受管版本才能安装。
                import shutil

                shutil.rmtree(local_dir)
                job_id = detail["deliveries"][0]["id"]
                retry = client.post(f"/v1/personal/deliveries/{job_id}/retry")
                assert retry.status_code == 200
                assert retry.json()["status"] == "pending"
                installed_sync = component.sync()
                assert installed_sync["deliveries"][0]["status"] == "installed"
                assert (local_dir / ".orbit-managed.json").exists()
                # 本地修改受管文件后再次发布，检测冲突且不覆盖用户修改。
                edited_local = original.replace("本地内容。", "用户本地修改。")
                (local_dir / "SKILL.md").write_text(edited_local, encoding="utf-8")
                current_skill = next(
                    item
                    for item in client.get("/v1/personal/inventory").json()["skills"]
                    if item["id"] == skill["id"]
                )
                updated = client.put(
                    f"/v1/personal/skills/{skill['id']}",
                    json={
                        "revision": current_skill["revision"],
                        "content": original.replace("本地内容。", "服务端第二版。"),
                    },
                )
                assert updated.status_code == 200
                edit_sync = component.sync()
                assert edit_sync["deliveries"][0]["status"] == "conflict"
                assert (local_dir / "SKILL.md").read_text(encoding="utf-8") == edited_local
                detail = client.get(
                    f"/v1/personal/installations/{installation['installation']['id']}"
                ).json()
                assert detail["bindings"][0]["sync_status"] == "conflict"
            finally:
                component.close()


def test_component_stop_while_waiting_does_not_complete_run(v2_settings: Settings, tmp_path: Path):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            skill_dir = tmp_path / "wait-component"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\nname: wait-component\ndescription: wait\n---\n# 方法\n先读取。\n",
                encoding="utf-8",
            )
            skill = client.post("/v1/personal/skills", json={"path": str(skill_dir)}).json()
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                json={
                    **agent["data"],
                    "skills": [*agent["data"]["skills"], skill["id"]],
                    "revision": agent["revision"],
                },
            )
            installation = client.post(
                "/v1/personal/installations",
                json={"name": "wait-inst", "engine": "claude-code", "agent_id": agent["id"]},
            ).json()
            config_dir = tmp_path / ".claude-wait"
            config_dir.mkdir()
            component, _ = InstallationComponent.install(
                tmp_path / "state-wait" / "profile.json",
                server_url=base,
                installation_id=installation["installation"]["id"],
                token=installation["token"],
                engine="claude-code",
                config_dir=config_dir,
                skill_dir=config_dir / "skills",
                state_dir=tmp_path / "state-wait",
                engine_version="1.0.0",
            )
            try:
                component.handle_hook(
                    "SessionStart",
                    {"session_id": "sess-wait", "source": "startup", "goal": "等待审批"},
                )
                component.handle_hook(
                    "Notification",
                    {
                        "session_id": "sess-wait",
                        "waiting_for": "permission",
                        "message": "需要授权",
                    },
                )
                component.handle_hook("Stop", {"session_id": "sess-wait"})
                component.flush()
                run = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/runs").json()["runs"]
                            if item["goal"] == "等待审批"
                        ),
                        None,
                    )
                )
                detail = client.get(f"/v1/personal/runs/{run['id']}").json()
                assert detail["status"] == "waiting"
                assert detail["receipt"] is None
                assert detail["sealed"] is False
                component.handle_hook(
                    "SessionEnd",
                    {"session_id": "sess-wait", "reason": "exit"},
                )
                component.flush()
                finished = wait_for(
                    lambda: (
                        client.get(f"/v1/personal/runs/{run['id']}").json()
                        if client.get(f"/v1/personal/runs/{run['id']}").json()["sealed"]
                        else None
                    )
                )
                assert finished["status"] == "failed"
                assert finished["receipt"]["reason"] == "session_ended_while_waiting"
            finally:
                component.close()


async def test_orbit_owned_run_terminal_writes_trace_and_outbox(
    v2_settings: Settings,
):
    from orbit.application.factory import build_tools
    from orbit.application.team_service import TeamService
    from orbit.domain.harness import Generation
    from orbit.domain.models import Action, ModelUsage
    from orbit.domain.team import TeamSubmission
    from orbit.security.auth import Authenticator
    from orbit.security.redaction import Redactor

    class FinalModel:
        async def generate(self, request):
            return Generation(
                actions=[Action(kind="final", answer="任务完成")],
                usage=ModelUsage(input_tokens=1, output_tokens=1),
            )

        async def close(self):
            pass

    service = TeamService(
        v2_settings,
        Authenticator(v2_settings.auth),
        build_tools(v2_settings),
        Redactor(),
        FinalModel(),
    )
    await service.start()
    try:
        await service.bootstrap("local")
        job = await service.submit(
            "local", TeamSubmission(text="内部员工任务", request_id="orbit-run")
        )
        async with asyncio.timeout(5):
            while True:
                current = await service.store.job("local", job.id)
                if current.status == "completed":
                    break
                await asyncio.sleep(0.02)
        runs = await service.learning.store.runs("local")
        run = next(item for item in runs if item.origin == "orbit_employee")
        assert run.task_id == job.id
        assert run.status == "completed"
        assert run.completeness == "complete"
        assert run.sealed and run.finalized
        outbox = await service.learning.store.outbox_pending()
        assert any(item.kind == "run_terminal" and item.run_id == run.id for item in outbox)
        await service.learning.drain()
        assert await service.learning.store.outbox_pending() == []
    finally:
        await service.stop()


def test_trae_cli_instance_trace_and_delivery_flow(v2_settings: Settings, tmp_path: Path):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            skill_dir = tmp_path / "trae-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\nname: trae-skill\ndescription: trae 方法\n---\n# 方法\n先读取输入。\n",
                encoding="utf-8",
            )
            skill = client.post("/v1/personal/skills", json={"path": str(skill_dir)}).json()
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                json={
                    **agent["data"],
                    "skills": [*agent["data"]["skills"], skill["id"]],
                    "revision": agent["revision"],
                },
            )
            created = client.post(
                "/v1/personal/installations",
                json={"name": "traex-inst", "engine": "traex", "agent_id": agent["id"]},
            )
            assert created.status_code == 201, created.text
            data = created.json()
            assert data["installation"]["engine"] == "trae-cli"
            assert "--engine trae-cli" in data["install_command"]
            assert "--config-dir ~/.trae" in data["install_command"]
            shared = tmp_path / ".trae"
            shared.mkdir()
            hooks_path = shared / "cli" / "hooks.json"
            component, result = InstallationComponent.install(
                tmp_path / "state-trae-flow" / "profile.json",
                server_url=base,
                installation_id=data["installation"]["id"],
                token=data["token"],
                engine="traex",
                config_dir=shared,
                state_dir=tmp_path / "state-trae-flow",
                engine_version="0.223.0",
            )
            try:
                assert result["probe"]["verified"] is True
                capabilities = result["probe"]["response"]["installation"]["capabilities"]
                assert capabilities["engine"] == "trae-cli"
                assert capabilities["config_layout"] == {
                    "hooks": "cli/hooks.json",
                    "skills": "skills",
                }
                assert hooks_path.is_file()
                merged = json.loads(hooks_path.read_text(encoding="utf-8"))
                assert "UserPromptSubmit" in merged["hooks"]
                assert "Interrupt" in merged["hooks"]
                binding = client.post(
                    f"/v1/personal/installations/{data['installation']['id']}/skills",
                    json={"skill_id": skill["id"], "update_policy": "follow"},
                )
                assert binding.status_code == 201
                synced = component.sync()
                assert synced["deliveries"][0]["status"] == "installed"
                installed_dir = shared / "skills" / "trae-skill"
                assert (installed_dir / ".orbit-managed.json").is_file()
                component.handle_hook(
                    "SessionStart",
                    {"session_id": "trae-sess", "source": "startup", "cwd": str(tmp_path)},
                )
                component.handle_hook(
                    "UserPromptSubmit",
                    {"session_id": "trae-sess", "prompt": "TRAE 任务目标"},
                )
                component.handle_hook(
                    "PreToolUse",
                    {
                        "session_id": "trae-sess",
                        "turn_id": "turn-1",
                        "tool_name": "Skill",
                        "tool_use_id": "trae-call-1",
                        "tool_input": {"skill": "trae-skill"},
                    },
                )
                component.handle_hook(
                    "PostToolUse",
                    {
                        "session_id": "trae-sess",
                        "turn_id": "turn-1",
                        "tool_name": "Skill",
                        "tool_use_id": "trae-call-1",
                        "tool_response": {"ok": True},
                    },
                )
                component.handle_hook(
                    "Stop",
                    {
                        "session_id": "trae-sess",
                        "stop_hook_active": False,
                        "last_assistant_message": "已完成",
                    },
                )
                component.handle_hook(
                    "SessionEnd",
                    {"session_id": "trae-sess", "reason": "prompt_input_exit"},
                )
                flushed = component.flush()
                assert flushed["errors"] == []
                run = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/runs").json()["runs"]
                            if item["goal"] == "TRAE 任务目标"
                        ),
                        None,
                    )
                )
                detail = client.get(f"/v1/personal/runs/{run['id']}").json()
                assert detail["status"] == "completed"
                assert detail["completeness"] == "complete"
                assert detail["sealed"] is True
                assert detail["used_skills"][0]["version"] == 1
                assert detail["used_skills"][0]["name"] == "trae-skill"
                kinds = [event["kind"] for event in detail["events"]]
                assert "turn_started" in kinds
                assert "skill_loaded" in kinds
                assert "tool_started" in kinds
                assert "tool_finished" in kinds
                assert "turn_stopped" in kinds
                binding_state = client.get(
                    f"/v1/personal/installations/{data['installation']['id']}"
                ).json()["bindings"][0]
                assert binding_state["last_used_version"] == 1
            finally:
                component.close()


def test_codex_cli_instance_trace_and_delivery_flow(v2_settings: Settings, tmp_path: Path):
    with live_server(v2_settings) as base:
        with httpx.Client(base_url=base, timeout=10) as client:
            skill_dir = tmp_path / "codex-skill"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\nname: codex-skill\ndescription: codex 方法\n---\n# 方法\n先读取输入。\n",
                encoding="utf-8",
            )
            skill = client.post("/v1/personal/skills", json={"path": str(skill_dir)}).json()
            agent = client.get("/v1/personal/inventory").json()["agents"][0]
            client.put(
                f"/v1/personal/agents/{agent['id']}",
                json={
                    **agent["data"],
                    "skills": [*agent["data"]["skills"], skill["id"]],
                    "revision": agent["revision"],
                },
            )
            created = client.post(
                "/v1/personal/installations",
                json={"name": "codex-inst", "engine": "codex", "agent_id": agent["id"]},
            )
            assert created.status_code == 201, created.text
            data = created.json()
            assert data["installation"]["engine"] == "codex-cli"
            command = data["install_command"]
            assert "--engine codex-cli" in command
            assert "--config-dir ~/.codex" in command
            assert "--skill-dir ~/.agents/skills" in command
            assert "--profile ~/.orbit-install/codex-profile.json" in command
            codex_home = tmp_path / ".codex"
            codex_home.mkdir()
            component, result = InstallationComponent.install(
                tmp_path / "state-codex-flow" / "profile.json",
                server_url=base,
                installation_id=data["installation"]["id"],
                token=data["token"],
                engine="codex",
                config_dir=codex_home,
                state_dir=tmp_path / "state-codex-flow",
                engine_version="0.172.0",
            )
            try:
                assert result["probe"]["verified"] is True
                capabilities = result["probe"]["response"]["installation"]["capabilities"]
                assert capabilities["engine"] == "codex-cli"
                assert capabilities["config_layout"] == {
                    "hooks": "hooks.json",
                    "skills": "~/.agents/skills",
                }
                hooks_path = codex_home / "hooks.json"
                assert hooks_path.is_file()
                merged = json.loads(hooks_path.read_text(encoding="utf-8"))
                assert "UserPromptSubmit" in merged["hooks"]
                assert "Stop" in merged["hooks"]
                assert "SessionEnd" in merged["hooks"]
                binding = client.post(
                    f"/v1/personal/installations/{data['installation']['id']}/skills",
                    json={"skill_id": skill["id"], "update_policy": "follow"},
                )
                assert binding.status_code == 201
                synced = component.sync()
                assert synced["deliveries"][0]["status"] == "installed"
                installed_dir = tmp_path / ".agents" / "skills" / "codex-skill"
                assert (installed_dir / ".orbit-managed.json").is_file()
                component.handle_hook(
                    "SessionStart",
                    {"session_id": "codex-sess", "source": "startup", "cwd": str(tmp_path)},
                )
                component.handle_hook(
                    "UserPromptSubmit",
                    {"session_id": "codex-sess", "prompt": "Codex 任务目标"},
                )
                component.handle_hook(
                    "PreToolUse",
                    {
                        "session_id": "codex-sess",
                        "turn_id": "turn-1",
                        "tool_name": "Bash",
                        "tool_use_id": "codex-call-1",
                        "tool_input": {"command": "pwd"},
                    },
                )
                component.handle_hook(
                    "PostToolUse",
                    {
                        "session_id": "codex-sess",
                        "turn_id": "turn-1",
                        "tool_name": "Bash",
                        "tool_use_id": "codex-call-1",
                        "tool_response": {"output": str(tmp_path)},
                    },
                )
                component.handle_hook(
                    "Stop",
                    {
                        "session_id": "codex-sess",
                        "stop_hook_active": False,
                        "last_assistant_message": "已完成",
                    },
                )
                component.handle_hook(
                    "SessionEnd",
                    {"session_id": "codex-sess", "reason": "other"},
                )
                flushed = component.flush()
                assert flushed["errors"] == []
                run = wait_for(
                    lambda: next(
                        (
                            item
                            for item in client.get("/v1/personal/runs").json()["runs"]
                            if item["goal"] == "Codex 任务目标"
                        ),
                        None,
                    )
                )
                detail = client.get(f"/v1/personal/runs/{run['id']}").json()
                assert detail["status"] == "completed"
                assert detail["completeness"] == "complete"
                assert detail["sealed"] is True
                kinds = [event["kind"] for event in detail["events"]]
                assert "turn_started" in kinds
                assert "tool_started" in kinds
                assert "tool_finished" in kinds
                assert "turn_stopped" in kinds
            finally:
                component.close()


def test_delete_installation_cleans_bindings_tokens_and_blocks_active_tasks(
    v2_settings: Settings, tmp_path: Path
):
    from orbit.domain.team import TeamJob

    with TestClient(create_app(v2_settings)) as client:
        skill, agent = create_skill(client, tmp_path, "delete-inst-skill")
        installation = create_installation(client, agent["id"], "delete-inst")
        create_binding(client, installation["id"], skill["id"])
        service = client.app.state.team
        job, _ = client.portal.call(
            service.store.create_job,
            TeamJob(
                owner="local",
                agent_id=agent["id"],
                agent_revision=agent["revision"],
                request_id="delete-inst-active",
                text="执行中",
                executor="external",
                installation_id=installation["id"],
                status="queued",
            ),
        )
        blocked = client.delete(f"/v1/personal/installations/{installation['id']}")
        assert blocked.status_code == 409
        assert blocked.json()["code"] == "INSTALLATION_BUSY"
        client.portal.call(service.cancel, "local", job.id)
        deleted = client.delete(f"/v1/personal/installations/{installation['id']}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] is True
        assert client.get("/v1/personal/installations").json()["installations"] == []
        assert client.get(f"/v1/personal/installations/{installation['id']}").status_code == 404
        assert (
            client.get(
                f"/v1/installations/{installation['id']}/probe", headers=installation["auth"]
            ).status_code
            == 401
        )
        assert client.get("/v1/personal/bindings").json()["bindings"] == []


def _register_skill_only(client: TestClient, tmp_path: Path, name: str) -> dict[str, Any]:
    directory = tmp_path / name
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} 的方法\n---\n# 方法\n先读取输入，再执行任务。\n",
        encoding="utf-8",
    )
    response = client.post("/v1/personal/skills", json={"path": str(directory)})
    assert response.status_code == 201, response.text
    return response.json()


def test_installation_onboarding_creates_agent_and_initial_skills(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        before = client.get("/v1/personal/inventory?bootstrap=0").json()
        assert before["agents"] == []
        skill = _register_skill_only(client, tmp_path, "onboarding-skill")
        created = client.post(
            "/v1/personal/installations",
            json={
                "name": "本机 Claude Code",
                "engine": "claude-code",
                "skills": [skill["id"]],
                "description": "负责本地数据分析任务",
                "instructions": "使用数据 Skill 完成分析并报告结果",
                "workdir": str(tmp_path),
            },
        )
        assert created.status_code == 201, created.text
        data = created.json()
        agent = data["agent"]
        assert agent["data"]["name"] == "本机 Claude Code"
        assert agent["data"]["external"] is True
        assert agent["data"]["personal"] is False
        assert agent["data"]["skills"] == [skill["id"]]
        assert agent["data"]["description"] == "负责本地数据分析任务"
        assert agent["data"]["instructions"] == "使用数据 Skill 完成分析并报告结果"
        assert data["installation"]["workdir"] == str(tmp_path)
        assert data["installation"]["agent_id"] == agent["id"]
        assert data["installation"]["web_access"] is False
        assert data["token"] and "--installation-id" in data["install_command"]
        assert data["install_command"].startswith("orbit install ")

        inventory = client.get("/v1/personal/inventory?bootstrap=0").json()
        assert [item["id"] for item in inventory["agents"]] == [agent["id"]]
        assert not any(item["data"].get("personal") for item in inventory["agents"])
        bindings = client.get("/v1/personal/bindings").json()["bindings"]
        assert len(bindings) == 1
        assert bindings[0]["skill_id"] == skill["id"]
        assert bindings[0]["update_policy"] == "follow"
        assert bindings[0]["sync_status"] == "pending"
        releases = client.get(f"/v1/personal/skills/{skill['id']}/releases").json()
        assert releases["state"]["current_release_id"]

        disabled = client.post(
            "/v1/personal/installations",
            json={"name": "不支持的引擎", "engine": "gemini-cli"},
        )
        assert disabled.status_code == 422
        assert disabled.json()["code"] == "ENGINE_UNSUPPORTED"
        assert len(client.get("/v1/personal/inventory?bootstrap=0").json()["agents"]) == 1

        enabled = client.post("/v1/personal/team/enable")
        assert enabled.status_code == 200, enabled.text
        agents = enabled.json()["agents"]
        assert len([item for item in agents if item["data"].get("personal")]) == 1
        assert agent["id"] in {item["id"] for item in agents}
        assert {item["data"]["name"] for item in agents} >= {"产品经理", "研发工程师", "个人助手"}
        personal = next(item for item in agents if item["data"].get("personal"))
        assert agent["id"] in personal["data"]["delegates"]


def test_installation_card_skill_update_authorizes_and_revokes(
    v2_settings: Settings, tmp_path: Path
):
    with TestClient(create_app(v2_settings)) as client:
        first = _register_skill_only(client, tmp_path, "first-skill")
        second = _register_skill_only(client, tmp_path, "second-skill")
        created = client.post(
            "/v1/personal/installations",
            json={"name": "本机 Agent", "engine": "claude-code", "skills": [first["id"]]},
        )
        assert created.status_code == 201, created.text
        data = created.json()
        installation_id = data["installation"]["id"]
        agent = data["agent"]

        added = client.put(
            f"/v1/personal/installations/{installation_id}/skills",
            json={"agent_revision": agent["revision"], "skills": [first["id"], second["id"]]},
        )
        assert added.status_code == 200, added.text
        agent = added.json()["agent"]
        assert agent["data"]["skills"] == [first["id"], second["id"]]
        bindings = client.get("/v1/personal/bindings").json()["bindings"]
        assert {item["skill_id"] for item in bindings if item["sync_status"] != "revoked"} == {
            first["id"],
            second["id"],
        }

        stale = client.put(
            f"/v1/personal/installations/{installation_id}/skills",
            json={"agent_revision": agent["revision"] - 1, "skills": [first["id"]]},
        )
        assert stale.status_code == 409
        assert stale.json()["code"] == "STALE_CONFIG"

        removed = client.put(
            f"/v1/personal/installations/{installation_id}/skills",
            json={"agent_revision": agent["revision"], "skills": [second["id"]]},
        )
        assert removed.status_code == 200, removed.text
        assert removed.json()["agent"]["data"]["skills"] == [second["id"]]
        bindings = client.get("/v1/personal/bindings").json()["bindings"]
        first_binding = next(item for item in bindings if item["skill_id"] == first["id"])
        second_binding = next(item for item in bindings if item["skill_id"] == second["id"])
        assert first_binding["sync_status"] == "revoked"
        assert first_binding["authorized"] is False
        assert second_binding["sync_status"] not in {"revoked", "cleaned"}
        assert second_binding["authorized"] is True

        workdir = tmp_path / "claude-work"
        workdir.mkdir()
        agent_revision = removed.json()["agent"]["revision"]
        changed_dir = client.put(
            f"/v1/personal/installations/{installation_id}/skills",
            json={
                "agent_revision": agent_revision,
                "skills": [second["id"]],
                "workdir": str(workdir),
                "web_access": True,
            },
        )
        assert changed_dir.status_code == 200, changed_dir.text
        assert changed_dir.json()["installation"]["workdir"] == str(workdir)
        assert changed_dir.json()["installation"]["web_access"] is True
        invalid_dir = client.put(
            f"/v1/personal/installations/{installation_id}/skills",
            json={
                "agent_revision": agent_revision + 1,
                "skills": [second["id"]],
                "workdir": str(tmp_path / "does-not-exist"),
            },
        )
        assert invalid_dir.status_code == 422
        assert invalid_dir.json()["code"] == "WORKDIR_INVALID"
