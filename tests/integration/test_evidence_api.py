from fastapi.testclient import TestClient

from orbit.config.models import AuthConfig, CredentialConfig
from orbit.entrypoints.api import create_app
from tests.support.polling import wait_for_task


def test_task_reports_and_evidence_are_owner_scoped(settings, monkeypatch):
    monkeypatch.setenv("TEST_ALICE_TOKEN", "a" * 40)
    monkeypatch.setenv("TEST_BOB_TOKEN", "b" * 40)
    settings.auth = AuthConfig(
        enabled=True,
        credentials=[
            CredentialConfig(name="alice", token_env="TEST_ALICE_TOKEN"),
            CredentialConfig(name="bob", token_env="TEST_BOB_TOKEN"),
        ],
    )
    alice = {"Authorization": "Bearer " + "a" * 40}
    bob = {"Authorization": "Bearer " + "b" * 40}
    with TestClient(create_app(settings)) as client:
        task = client.post(
            "/v1/tasks",
            headers=alice,
            json={
                "task": "指标简报",
                "workflow": "metric_brief",
                "inputs": {"path": "examples/data/metrics.csv"},
            },
        ).json()
        result = wait_for_task(client, task["task_id"], alice)
        assert result["report"]["completed"] is True
        assert result["report"]["usage"]["tool_calls"] == 2
        assert result["report"]["usage"]["model_calls"] == 0
        assert result["report"]["usage"]["input_tokens"] == 0
        assert result["output"]["summary"]["total"] == 162
        url = f"/v1/tasks/{task['task_id']}/evidence"
        catalog = client.get(url, headers=alice).json()
        assert len(catalog["evidence"]) == 2
        evidence_id = catalog["evidence"][0]["evidence_id"]
        page = client.get(f"{url}/{evidence_id}?limit=5", headers=alice).json()
        assert len(page["content"]) == 5
        assert page["next_offset"] == 5
        assert client.get(url, headers=bob).status_code == 404
        assert client.get(f"{url}/{evidence_id}", headers=bob).status_code == 404
        assert client.get(f"{url}/missing", headers=alice).status_code == 404
