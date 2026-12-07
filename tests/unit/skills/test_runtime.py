import sys

import pytest

from orbit.config.models import SkillsConfig, ToolConfig
from orbit.domain.models import Action, Principal, ToolResult
from orbit.skills.catalog import SkillCatalog
from orbit.skills.runtime import SkillRuntime
from orbit.tools.cli import CLITool
from tests.unit.skills.test_catalog import make_skill


def runtime_for(root, **settings):
    catalog = SkillCatalog(SkillsConfig(directories=[str(root)], **settings))
    catalog.discover()
    return SkillRuntime(catalog)


async def test_activation_is_deduplicated_and_instructions_survive_observation_pruning(
    tmp_path, make_context
):
    make_skill(tmp_path, "sample-skill", "KEEP_SKILL_INSTRUCTIONS")
    runtime = runtime_for(tmp_path)
    context = make_context()
    assert (await runtime.activate("sample-skill", context)).ok
    assert (await runtime.activate("sample-skill", context)).cached
    assert context.budget.snapshot().tool_calls == 1
    for index in range(10):
        context.memory.observe(
            Action(kind="tool", name=f"query_{index}"),
            ToolResult(ok=True, output={"data": "x" * 3000}),
        )
    history = context.memory.render({}, max_tokens=1200)
    assert history[0]["active_skills"][0]["instructions"] == "KEEP_SKILL_INSTRUCTIONS"
    with pytest.raises(ValueError):
        context.memory.render({}, max_tokens=100)
    assert context.memory.active_skills["sample-skill"].instructions == "KEEP_SKILL_INSTRUCTIONS"


async def test_skill_permissions_and_explicit_only_activation(tmp_path, make_context):
    folder = make_skill(tmp_path, "sample-skill")
    source = folder / "SKILL.md"
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "description:", "disable-model-invocation: true\ndescription:"
        ),
        encoding="utf-8",
    )
    runtime = runtime_for(tmp_path)
    context = make_context()
    assert (await runtime.activate("sample-skill", context)).error.code == "SKILL_ACCESS_DENIED"
    assert (await runtime.activate("sample-skill", context, explicit=True)).ok
    forbidden = make_context(principal=Principal(name="limited", allowed_skills=[]))
    assert (
        await runtime.activate("sample-skill", forbidden, explicit=True)
    ).error.code == "SKILL_ACCESS_DENIED"


async def test_unbound_scripts_are_never_executed(tmp_path, make_context):
    folder = make_skill(tmp_path, "sample-skill")
    (folder / "scripts").mkdir()
    marker = tmp_path / "executed"
    (folder / "scripts/run.py").write_text(
        f"from pathlib import Path; Path({str(marker)!r}).touch()", encoding="utf-8"
    )
    runtime = runtime_for(tmp_path)
    context = make_context()
    assert (await runtime.activate("sample-skill", context)).ok
    result = await runtime.script("sample-skill", {"path": "scripts/run.py"}, context)
    assert result.error.code == "SKILL_SCRIPT_NOT_REGISTERED"
    assert not marker.exists()


async def test_bound_script_still_obeys_tool_write_permissions(tmp_path, make_context):
    folder = make_skill(tmp_path, "sample-skill")
    (folder / "scripts").mkdir()
    marker = tmp_path / "executed"
    script = folder / "scripts/run.py"
    script.write_text(f"from pathlib import Path; Path({str(marker)!r}).touch()", encoding="utf-8")
    runtime = runtime_for(
        tmp_path,
        script_bindings=[
            {"skill": "sample-skill", "path": "scripts/run.py", "tool": "bound_script"}
        ],
    )
    tool = CLITool(
        ToolConfig(
            name="bound_script",
            kind="cli",
            description="写操作",
            permission="writable",
            command=[sys.executable, str(script)],
            workdir=str(folder),
        )
    )
    context = make_context(tool)
    assert (await runtime.activate("sample-skill", context)).ok
    result = await runtime.script("sample-skill", {"path": "scripts/run.py"}, context)
    assert result.error.code == "PERMISSION_DENIED"
    assert not marker.exists()
