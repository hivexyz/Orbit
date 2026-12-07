from fastapi.testclient import TestClient

from orbit.config.models import AuthConfig, CredentialConfig
from orbit.entrypoints.api import create_app
from tests.support.polling import wait_for_task


def test_api_runs_workflow_and_exports_paged_trace(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
        response = client.post(
            "/v1/tasks",
            json={"task": "版本简报", "workflow": "version_brief"},
            headers={"Idempotency-Key": "version-001"},
        )
        assert response.status_code == 202
        task_id = response.json()["task_id"]
        assert response.headers["Location"] == f"/v1/tasks/{task_id}"
        result = wait_for_task(client, task_id)
        assert result["status"] == "succeeded"
        assert "Python" in result["output"]["brief"]
        listing = client.get("/v1/tasks?status=succeeded&limit=1").json()
        assert listing["tasks"][0]["task_id"] == task_id
        assert "output" not in listing["tasks"][0]
        assert client.get("/v1/tasks?before=expired-cursor").status_code == 400
        replayed = client.post(
            "/v1/tasks",
            json={"task": "版本简报", "workflow": "version_brief"},
            headers={"Idempotency-Key": "version-001"},
        )
        assert replayed.json()["task_id"] == task_id
        assert replayed.headers["Idempotency-Replayed"] == "true"
        conflict = client.post(
            "/v1/tasks", json={"task": "其他任务"}, headers={"Idempotency-Key": "version-001"}
        )
        assert conflict.status_code == 409

        first = client.get(f"/v1/tasks/{task_id}/trace?limit=2").json()
        second = client.get(f"/v1/tasks/{task_id}/trace?after={first['next_sequence']}").json()
        assert first["events"][0]["sequence"] == 1
        assert second["events"][0]["sequence"] == 3
        assert second["events"][-1]["event_type"] == "task_end"
        exported = client.get(f"/v1/tasks/{task_id}/trace?format=jsonl")
        assert exported.headers["content-type"].startswith("application/x-ndjson")
        assert len(exported.text.splitlines()) >= 7
        assert (
            client.put(
                f"/v1/tasks/{task_id}/feedback", json={"accepted": True, "comment": "正确"}
            ).status_code
            == 204
        )
        assert 'status="succeeded"' in client.get("/v1/metrics").text


def test_api_authentication_and_task_ownership(settings, monkeypatch):
    monkeypatch.setenv("TEST_ALICE_TOKEN", "a" * 40)
    monkeypatch.setenv("TEST_BOB_TOKEN", "b" * 40)
    settings.auth = AuthConfig(
        enabled=True,
        credentials=[
            CredentialConfig(name="alice", token_env="TEST_ALICE_TOKEN"),
            CredentialConfig(
                name="bob", token_env="TEST_BOB_TOKEN", allowed_tools=[], allowed_skills=[]
            ),
        ],
    )
    alice = {"Authorization": "Bearer " + "a" * 40}
    bob = {"Authorization": "Bearer " + "b" * 40}
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/catalog").status_code == 401
        assert client.get("/v1/catalog", headers=bob).json() == {
            "tools": [],
            "skills": [],
            "workflows": [],
        }
        response = client.post(
            "/v1/tasks", headers=alice, json={"task": "版本简报", "workflow": "version_brief"}
        )
        task_id = response.json()["task_id"]
        wait_for_task(client, task_id, alice)
        assert client.get(f"/v1/tasks/{task_id}", headers=bob).status_code == 404
        assert client.get(f"/v1/tasks/{task_id}/trace", headers=bob).status_code == 404
        assert client.post(f"/v1/tasks/{task_id}/cancel", headers=bob).status_code == 404
        assert (
            client.put(
                f"/v1/tasks/{task_id}/feedback", headers=bob, json={"accepted": True}
            ).status_code
            == 404
        )
        assert 'status="succeeded"' not in client.get("/v1/metrics", headers=bob).text


def test_api_enforces_input_size_and_schema(settings):
    with TestClient(create_app(settings)) as client:
        assert client.post("/v1/tasks", json={"task": " "}).status_code == 422
        assert (
            client.post("/v1/tasks", json={"task": "查询", "allow_writes": True}).status_code == 422
        )
        assert (
            client.post(
                "/v1/tasks", json={"task": "查询", "inputs": {"token": "sensitive"}}
            ).status_code
            == 422
        )
        response = client.post(
            "/v1/tasks", content=b"x" * 70000, headers={"Content-Type": "application/json"}
        )
        assert response.status_code == 413
        assert client.get("/v1/tasks/missing").status_code == 404
