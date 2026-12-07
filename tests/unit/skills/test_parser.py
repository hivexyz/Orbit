from pathlib import Path

import pytest

from orbit.skills.models import SkillError
from orbit.skills.parser import parse_metadata, read_frontmatter, read_instructions


def test_full_yaml_metadata_supports_multiline_and_nested_fields(tmp_path: Path):
    path = tmp_path / "sample-skill" / "SKILL.md"
    path.parent.mkdir()
    path.write_text(
        """---
name: sample-skill
description: |
  Read records.
  Use when processing data.
metadata:
  author: example
  version: "2.0"
license: MIT
compatibility: Requires Python
allowed-tools: py_version metric_summary
---
# Instructions
Read references/format.md.
""",
        encoding="utf-8",
    )
    header = read_frontmatter(path)
    meta = parse_metadata(header, path.parent.name)
    assert meta.description == "Read records.\nUse when processing data."
    assert meta.metadata == {"author": "example", "version": "2.0"}
    assert meta.allowed_tools == "py_version metric_summary"
    body, digest = read_instructions(path, 32768)
    assert body.startswith("# Instructions")
    assert len(digest) == 64


@pytest.mark.parametrize(
    "header",
    [
        "name: invalid_name\ndescription: sample",
        "name: -invalid\ndescription: sample",
        "name: sample--skill\ndescription: sample",
        "name: sample-skill\ndescription: ''",
        "name: sample-skill\ndescription: one\ndescription: two",
        "name: sample-skill\ndescription: sample\nmetadata:\n  version: 2.0",
        "name: sample-skill\ndescription: sample\nallowed-tools: [read, bash]",
    ],
)
def test_invalid_frontmatter_is_rejected(header):
    with pytest.raises(SkillError):
        parse_metadata(header, "sample-skill")


def test_directory_name_validation_can_be_relaxed_explicitly():
    header = "name: sample-skill\ndescription: sample"
    with pytest.raises(SkillError, match="目录名"):
        parse_metadata(header, "alias")
    assert parse_metadata(header, "alias", strict_names=False).name == "sample-skill"


def test_indented_separator_inside_yaml_scalar_is_not_a_closing_delimiter(tmp_path):
    path = tmp_path / "SKILL.md"
    path.write_text(
        "---\nname: sample-skill\ndescription: |\n  before\n  ---\n  after\n---\nBody",
        encoding="utf-8",
    )
    meta = parse_metadata(read_frontmatter(path), "sample-skill")
    assert meta.description == "before\n---\nafter"


@pytest.mark.parametrize("text", ["no frontmatter", "---\nname: sample-skill", "\x00\xff"])
def test_invalid_document_header_is_rejected(tmp_path, text):
    path = tmp_path / "SKILL.md"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SkillError):
        read_frontmatter(path)
