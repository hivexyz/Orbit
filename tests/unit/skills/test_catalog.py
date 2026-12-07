import json

from orbit.config.models import SkillsConfig
from orbit.skills.catalog import SkillCatalog


def make_skill(root, name, body="# Instructions\nRead the reference."):
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Use {name} when processing records\n---\n{body}",
        encoding="utf-8",
    )
    return folder


def test_discovery_discloses_only_metadata_and_activation_loads_body(tmp_path):
    folder = make_skill(tmp_path, "sample-skill", "PRIVATE_BODY_MARKER")
    (folder / "references").mkdir()
    (folder / "references/format.md").write_text("Reference data", encoding="utf-8")
    catalog = SkillCatalog(SkillsConfig(directories=[str(tmp_path)]))
    catalog.discover()
    disclosure = catalog.list()[0].disclosure()
    assert set(disclosure) == {"name", "description"}
    assert "PRIVATE_BODY_MARKER" not in json.dumps(disclosure)
    active = catalog.activate("sample-skill")
    assert active.instructions == "PRIVATE_BODY_MARKER"
    assert active.resources == ["references/format.md"]


def test_first_directory_wins_name_collision_and_disabled_skills_are_hidden(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    make_skill(first, "sample-skill", "first")
    make_skill(second, "sample-skill", "second")
    make_skill(first, "disabled-skill")
    catalog = SkillCatalog(
        SkillsConfig(directories=[str(first), str(second)], disabled=["disabled-skill"])
    )
    catalog.discover()
    assert catalog.activate("sample-skill").instructions == "first"
    assert [entry.name for entry in catalog.list()] == ["sample-skill"]
    assert any(item.code == "SKILL_SHADOWED" for item in catalog.diagnostics)


def test_marketplace_resolves_local_plugin_source_and_explicit_skill_paths(tmp_path):
    make_skill(tmp_path / "plugins/local/skills", "sample-skill")
    manifest = tmp_path / ".claude-plugin/marketplace.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps({"plugins": [{"source": "./plugins/local", "skills": ["skills/sample-skill"]}]}),
        encoding="utf-8",
    )
    catalog = SkillCatalog(SkillsConfig(directories=[str(tmp_path)]))
    catalog.discover()
    assert catalog.list()[0].source_type == "claude-marketplace"


def test_marketplace_targets_share_the_directory_scan_limit(tmp_path):
    make_skill(tmp_path / "skills", "first-skill")
    make_skill(tmp_path / "skills", "second-skill")
    manifest = tmp_path / ".claude-plugin/marketplace.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps({"plugins": [{"skills": ["skills/first-skill", "skills/second-skill"]}]}),
        encoding="utf-8",
    )
    catalog = SkillCatalog(SkillsConfig(directories=[str(tmp_path)], max_directories=2))
    catalog.discover()
    assert len(catalog.list()) == 1
    assert any(item.code == "SKILL_SCAN_LIMIT" for item in catalog.diagnostics)
