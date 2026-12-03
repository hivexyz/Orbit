import pytest

from orbit.config.models import AuthConfig, CredentialConfig, ToolConfig
from orbit.domain.models import Principal
from orbit.security.auth import Authenticator
from orbit.security.exceptions import AccessDenied
from orbit.security.policy import authorize
from orbit.security.redaction import Redactor


def test_authenticator_matches_callers_without_token_echo(monkeypatch):
    monkeypatch.setenv("TEST_FIRST_TOKEN", "a" * 40)
    monkeypatch.setenv("TEST_SECOND_TOKEN", "b" * 40)
    auth = Authenticator(
        AuthConfig(
            enabled=True,
            credentials=[
                CredentialConfig(name="first", token_env="TEST_FIRST_TOKEN"),
                CredentialConfig(name="second", token_env="TEST_SECOND_TOKEN", allow_writes=True),
            ],
        )
    )
    assert auth.authenticate("a" * 40).name == "first"
    assert auth.authenticate("b" * 40).allow_writes is True
    with pytest.raises(AccessDenied, match="无效"):
        auth.authenticate("wrong")
    with pytest.raises(AccessDenied, match="不可用"):
        auth.principal("missing")


@pytest.mark.parametrize("token", ["short", "", "凭据" * 32])
def test_authenticator_rejects_weak_tokens(monkeypatch, token):
    monkeypatch.setenv("TEST_API_TOKEN", token)
    with pytest.raises(ValueError):
        Authenticator(
            AuthConfig(
                enabled=True,
                credentials=[
                    CredentialConfig(name="caller", token_env="TEST_API_TOKEN"),
                ],
            )
        )


@pytest.mark.parametrize(
    "tools,writes,permission,allowed",
    [
        (["*"], False, "readonly", True),
        (["*"], False, "writable", False),
        (["sample"], True, "writable", True),
        ([], True, "readonly", False),
    ],
)
def test_authorize_enforces_tool_and_write_grants(tools, writes, permission, allowed):
    tool = ToolConfig(name="sample", kind="builtin", description="示例", permission=permission)
    principal = Principal(name="caller", allowed_tools=tools, allow_writes=writes)
    if allowed:
        authorize(principal, tool)
    else:
        with pytest.raises(AccessDenied):
            authorize(principal, tool)


def test_redactor_cleans_nested_keys_and_free_text():
    redactor = Redactor(["literal-credential"])
    raw = {
        "PASSWORD": "sensitive",
        "nested": [{"access_token": "sensitive"}],
        "stdout": "Bearer credential password=hello literal-credential",
    }
    clean = redactor.redact(raw)
    assert clean["PASSWORD"] == "***"
    assert clean["nested"][0]["access_token"] == "***"
    assert clean["stdout"] == "Bearer *** password=*** ***"
    assert raw["PASSWORD"] == "sensitive"


def test_authenticator_rejects_non_ascii_input_without_internal_error(monkeypatch):
    monkeypatch.setenv("TEST_API_TOKEN", "a" * 40)
    auth = Authenticator(
        AuthConfig(
            enabled=True,
            credentials=[
                CredentialConfig(name="caller", token_env="TEST_API_TOKEN"),
            ],
        )
    )
    with pytest.raises(AccessDenied):
        auth.authenticate("非法凭据")
