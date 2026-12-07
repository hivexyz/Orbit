import json

from fastapi.testclient import TestClient

from orbit.config.models import AuthConfig, CredentialConfig
from orbit.domain.models import TaskRequest
from orbit.entrypoints.api import create_app
from orbit.security.redaction import Redactor
from orbit.storage.sqlite import TaskStore


def test_skill_api_discloses_metadata_and_enforces_skill_permissions(settings, monkeypatch):
    monkeypatch.setenv("TEST_API_TOKEN", "a" * 40)
    settings.auth = AuthConfig(
        enabled=True,
        credentials=[
            CredentialConfig(
                name="reader", token_env="TEST_API_TOKEN", allowed_skills=["version-brief"]
            )
        ],
    )
    headers = {"Authorization": "Bearer " + "a" * 40}
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/skills").status_code == 401
        visible = client.get("/v1/skills", headers=headers).json()["skills"]
        assert [entry["name"] for entry in visible] == ["version-brief"]
        assert set(visible[0]) == {"name", "description"}
        assert "Python" in visible[0]["description"]
        assert "instructions" not in visible[0]
        detail = client.get("/v1/skills/version-brief", headers=headers).json()
        assert "py_version" in detail["instructions"]
        resource = client.get(
            "/v1/skills/version-brief/resources",
            params={"path": "references/scope.md"},
            headers=headers,
        )
        assert resource.status_code == 200
        assert "Python" in resource.json()["content"]
        assert client.get("/v1/skills/metric-brief", headers=headers).status_code == 404
        traversal = client.get(
            "/v1/skills/version-brief/resources",
            params={"path": "../metric-brief/SKILL.md"},
            headers=headers,
        )
        assert traversal.status_code == 422


async def test_old_request_without_workflow_field_preserves_idempotency(settings):
    store = TaskStore(settings.runtime, Redactor())
    await store.open()
    try:
        request = TaskRequest(task="旧任务", skill="version_brief")
        original, _ = await store.create("local", request, "old-key")
        old_json = request.model_dump(exclude={"workflow"})
        async with store.transaction() as connection:
            await connection.execute(
                "UPDATE tasks SET request=? WHERE task_id=?",
                (json.dumps(old_json), original.task_id),
            )
        replay, created = await store.create("local", request, "old-key")
        assert not created
        assert replay.task_id == original.task_id
    finally:
        await store.close()
