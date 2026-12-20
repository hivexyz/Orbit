"""共享测试装配；文件、账本和协程均由每个测试独立持有。"""

from pathlib import Path

import pytest

from orbit.agent.context import ExecutionContext
from orbit.config.settings import Settings
from orbit.domain.models import Principal
from orbit.security.redaction import Redactor
from orbit.tools.base import ToolRegistry
from tests.support.tools import RecordingTrace


@pytest.fixture
def make_symlink():
    def create(link: Path, target: Path, *, directory: bool = False) -> None:
        try:
            link.symlink_to(target, target_is_directory=directory)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Windows 当前账户无符号链接权限，请启用开发者模式")
            raise

    return create


@pytest.fixture
def make_context():
    def build(tool=None, principal=None, max_steps=8, secrets=None, **options):
        registry = ToolRegistry()
        if tool:
            registry.register(tool)
        trace = RecordingTrace()
        return ExecutionContext(
            "test-task",
            principal or Principal(name="test"),
            registry,
            trace,
            Redactor(secrets),
            max_steps,
            **options,
        )

    return build


@pytest.fixture
def settings(tmp_path: Path):
    config = Settings.load(Path(__file__).parents[1] / "config/orbit.yaml", env_file=None)
    config.runtime.database = str(tmp_path / "orbit.sqlite3")
    config.runtime.poll_interval_seconds = 0.01
    config.runtime.shutdown_grace_seconds = 0.1
    return config
