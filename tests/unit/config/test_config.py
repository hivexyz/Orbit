import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from orbit.config import settings as settings_module
from orbit.config.environment import environment_value, model_api_key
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
    root = Path(__file__).parents[3].resolve()
    assert Path(settings.tools[0].workdir) == root
    assert Path(settings.tools[1].allowed_paths[0]) == root / "examples/data"


@pytest.mark.parametrize("content", ["[]", "tools: []\nunknown: true", "tools: [{name: bad}]"])
def test_settings_load_rejects_invalid_files(tmp_path, content):
    source = tmp_path / "orbit.yaml"
    source.write_text(content, encoding="utf-8")
    with pytest.raises((ValueError, ValidationError)):
        Settings.load(source, env_file=None)


@pytest.mark.parametrize("suffix", [".bat", ".CMD"])
def test_settings_windows_rejects_implicit_shell_entrypoint(tmp_path, monkeypatch, suffix):
    command = tmp_path / ("tool" + suffix)
    command.touch()
    config = tmp_path / "orbit.yaml"

    config.write_text(
        yaml.safe_dump(
            {
                "tools": [
                    {
                        "name": "sample",
                        "description": "CLI",
                        "kind": "cli",
                        "command": [str(command)],
                        "workdir": str(tmp_path),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_module, "os", SimpleNamespace(name="nt", access=lambda *args: True, X_OK=os.X_OK)
    )
    with pytest.raises(ValueError, match="隐式使用 shell"):
        Settings.load(config, env_file=None)


def test_environment_value_requires_defined_named_variable(monkeypatch):
    monkeypatch.delenv("ORBIT_TEST_VALUE", raising=False)
    with pytest.raises(ValueError, match="缺少"):
        environment_value("ORBIT_TEST_VALUE")
    with pytest.raises(ValueError, match="名称"):
        environment_value("bad-name")
    monkeypatch.setenv("ORBIT_TEST_VALUE", "value")
    assert environment_value("ORBIT_TEST_VALUE") == "value"


def test_dotenv_supplies_model_connection_and_process_env_wins(tmp_path, monkeypatch):
    for name in ("ORBIT_MODEL_BASE_URL", "ORBIT_MODEL_NAME", "ORBIT_MODEL_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ORBIT_MODEL_NAME", "process-model")
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "ORBIT_MODEL_BASE_URL=https://dotenv.example/v1",
                "ORBIT_MODEL_NAME=dotenv-model",
                "ORBIT_MODEL_API_KEY=dotenv-key",
            ]
        ),
        encoding="utf-8",
    )
    source = tmp_path / "orbit.yaml"
    source.write_text("planner:\n  kind: openai\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    loaded = Settings.load(source)

    assert loaded.planner.base_url == "https://dotenv.example/v1"
    assert loaded.planner.model == "process-model"
    assert model_api_key(loaded.planner) == "dotenv-key"


def test_dotenv_can_be_disabled(tmp_path, monkeypatch):
    for name in ("ORBIT_MODEL_BASE_URL", "ORBIT_MODEL_NAME"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text("ORBIT_MODEL_BASE_URL=https://dotenv.example/v1\n")
    source = tmp_path / "orbit.yaml"
    source.write_text("planner:\n  kind: openai\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    loaded = Settings.load(source, env_file=None)

    assert loaded.planner.base_url == "https://api.openai.com/v1"


def test_explicit_yaml_model_settings_take_precedence_over_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("ORBIT_MODEL_BASE_URL", "https://env.example/v1")
    monkeypatch.setenv("ORBIT_MODEL_NAME", "env-model")
    source = tmp_path / "orbit.yaml"
    source.write_text(
        "planner:\n  kind: openai\n  base_url: https://yaml.example/v1\n  model: yaml-model\n",
        encoding="utf-8",
    )

    loaded = Settings.load(source, env_file=None)

    assert loaded.planner.base_url == "https://yaml.example/v1"
    assert loaded.planner.model == "yaml-model"


def test_environment_model_url_is_validated(tmp_path, monkeypatch):
    monkeypatch.setenv("ORBIT_MODEL_BASE_URL", "ftp://invalid.example/v1")
    source = tmp_path / "orbit.yaml"
    source.write_text("planner:\n  kind: openai\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="HTTP"):
        Settings.load(source, env_file=None)


def test_auth_config_requires_credentials():
    with pytest.raises(ValidationError, match="credentials"):
        AuthConfig(enabled=True)


@pytest.mark.parametrize("url", ["file:///tmp/model", "https://user:pass@example.com/v1"])
def test_planner_config_rejects_invalid_endpoints(url):
    with pytest.raises(ValidationError):
        PlannerConfig(base_url=url)
