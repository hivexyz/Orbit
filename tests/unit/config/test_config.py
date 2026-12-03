import sys

import pytest
from pydantic import ValidationError

from orbit.config.environment import environment_value
from orbit.config.models import AuthConfig, PlannerConfig, ToolConfig
from orbit.config.settings import Settings


@pytest.mark.parametrize(
    "override",
    [
        {"permission": "writable", "idempotent": True, "retry": {"max_attempts": 2}},
        {"retry": {"max_attempts": 2}},
        {"network": "deny"},
        {"input_schema": {"type": "array"}},
    ],
)
def test_tool_config_rejects_unsupported_contracts(override):
    with pytest.raises(ValidationError):
        ToolConfig(name="sample", kind="builtin", description="测试工具", **override)


def test_tool_config_requires_all_positional_arguments(tmp_path):
    # 前序位置参数缺省会改变后序参数的含义，必须在启动时拒绝。
    with pytest.raises(ValidationError, match="位置参数"):
        ToolConfig(
            name="sample",
            kind="cli",
            description="测试工具",
            command=[sys.executable],
            workdir=str(tmp_path),
            arg_names=["first", "second"],
            input_schema={
                "type": "object",
                "properties": {
                    "first": {"type": "string"},
                    "second": {"type": "string"},
                },
                "required": ["second"],
                "additionalProperties": False,
            },
        )


def test_settings_resolves_paths_relative_to_config(settings):
    assert settings.tools[0].command[0] == sys.executable
    assert settings.tools[0].workdir.endswith("/Orbit")
    assert settings.tools[1].allowed_paths[0].endswith("/examples/data")


@pytest.mark.parametrize("content", ["[]", "tools: []\nunknown: true", "tools: [{name: bad}]"])
def test_settings_load_rejects_invalid_files(tmp_path, content):
    source = tmp_path / "orbit.yaml"
    source.write_text(content)
    with pytest.raises((ValueError, ValidationError)):
        Settings.load(source)


def test_environment_value_requires_defined_named_variable(monkeypatch):
    monkeypatch.delenv("ORBIT_TEST_VALUE", raising=False)
    with pytest.raises(ValueError, match="缺少"):
        environment_value("ORBIT_TEST_VALUE")
    with pytest.raises(ValueError, match="名称"):
        environment_value("bad-name")
    monkeypatch.setenv("ORBIT_TEST_VALUE", "value")
    assert environment_value("ORBIT_TEST_VALUE") == "value"


def test_auth_config_requires_credentials():
    with pytest.raises(ValidationError, match="credentials"):
        AuthConfig(enabled=True)


@pytest.mark.parametrize("url", ["file:///tmp/model", "https://user:pass@example.com/v1"])
def test_planner_config_rejects_invalid_endpoints(url):
    with pytest.raises(ValidationError):
        PlannerConfig(base_url=url)
