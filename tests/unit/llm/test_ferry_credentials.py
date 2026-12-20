import pytest

from orbit.application.harness import Harness
from orbit.application.service import TaskService
from orbit.config import Settings


async def test_ferry_service_and_sdk_start_without_model_credentials(monkeypatch, tmp_path):
    monkeypatch.delenv("ORBIT_FERRY_API_KEY", raising=False)
    monkeypatch.delenv("ORBIT_MODEL_API_KEY", raising=False)
    settings = Settings.load("config/ferry.yaml", env_file=None)
    settings.runtime.database = str(tmp_path / "ferry.sqlite3")
    service = TaskService(settings)
    await service.start()
    try:
        assert service.ready
        assert "Authorization" not in service.agent.planner.client.headers
        assert "Authorization" not in service.harness.runtime.model.client.headers
    finally:
        await service.stop()
    async with Harness(settings) as harness:
        assert harness.ready
        assert "Authorization" not in harness.runtime.model.client.headers


@pytest.mark.parametrize("factory", [TaskService, Harness])
def test_configured_model_credentials_remain_required(monkeypatch, factory):
    monkeypatch.delenv("ORBIT_MODEL_API_KEY", raising=False)
    settings = Settings.load("config/agent-skills.yaml", env_file=None)
    with pytest.raises(ValueError, match="缺少必要的环境变量 ORBIT_MODEL_API_KEY"):
        factory(settings)
