import pytest

from orbit.tools.base import ToolRegistry
from tests.support.tools import StubTool


def test_tool_registry_enforces_unique_names():
    registry = ToolRegistry()
    tool = StubTool()
    registry.register(tool)
    assert registry.get("sample") is tool
    assert registry.list() == [tool]
    with pytest.raises(ValueError, match="已注册"):
        registry.register(StubTool())
    with pytest.raises(KeyError):
        registry.get("missing")
