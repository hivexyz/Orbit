"""保护包边界，避免后续功能再次把入口或持久化耦合到执行核心。"""

import ast
from pathlib import Path

from orbit.agent import Agent
from orbit.agent.engine import Agent as Engine
from orbit.config import Settings
from orbit.config.settings import Settings as LoadedSettings
from orbit.llm.base import Planner
from orbit.workflows import Workflow
from orbit.workflows.base import Workflow as WorkflowContract


def _runtime_imports(node):
    if isinstance(node, ast.If) and (
        isinstance(node.test, ast.Name)
        and node.test.id == "TYPE_CHECKING"
        or isinstance(node.test, ast.Attribute)
        and node.test.attr == "TYPE_CHECKING"
    ):
        for child in node.orelse:
            yield from _runtime_imports(child)
        return
    if isinstance(node, ast.ImportFrom) and node.module:
        yield node.module
    elif isinstance(node, ast.Import):
        yield from (name.name for name in node.names)
    for child in ast.iter_child_nodes(node):
        yield from _runtime_imports(child)


def test_package_dependencies_follow_runtime_boundaries():
    root = Path(__file__).parents[2] / "src/orbit"
    allowed = {
        "domain": {"domain"},
        "config": {"config", "domain"},
        "llm": {"llm", "config", "domain"},
        "tools": {"tools", "config", "domain", "platform"},
        "platform": {"platform"},
        "skills": {"skills", "domain", "config"},
        "workflows": {"workflows", "domain"},
        "security": {"security", "config", "domain"},
        "storage": {"storage", "config", "domain", "security", "platform"},
        "agent": {"agent", "llm", "config", "domain", "security", "tools", "skills", "workflows"},
        "application": {
            "application",
            "agent",
            "llm",
            "config",
            "domain",
            "storage",
            "security",
            "tools",
            "skills",
            "workflows",
        },
    }
    violations = []
    for path in root.rglob("*.py"):
        package = path.relative_to(root).parts[0]
        if package not in allowed:
            continue
        for imported in _runtime_imports(ast.parse(path.read_text(encoding="utf-8"))):
            parts = imported.split(".")
            if parts[0] == "orbit" and len(parts) > 1 and parts[1] not in allowed[package]:
                violations.append(f"{path.relative_to(root)} -> {imported}")
    assert violations == []


def test_public_package_exports_are_the_canonical_objects():
    assert Agent is Engine
    assert Settings is LoadedSettings
    assert Workflow is WorkflowContract
    assert Planner.__module__ == "orbit.llm.base"
