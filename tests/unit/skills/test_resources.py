import pytest

from orbit.skills.models import SkillError
from orbit.skills.resources import read_resource, resolve_resource


def test_resource_reader_supports_unicode_text_pages_and_binary_assets(tmp_path):
    root = (tmp_path / "sample-skill").resolve()
    root.mkdir()
    (root / "guide.md").write_text("中文内容", encoding="utf-8")
    (root / "asset.bin").write_bytes(b"\xff\x00")
    result = read_resource(root, "guide.md", 1024, limit=2)
    assert result["content"] == "中文"
    assert result["next_offset"] == 2
    assert read_resource(root, "asset.bin", 1024)["encoding"] == "base64"


@pytest.mark.parametrize("relative", ["../outside", "/etc/passwd", ".env", "references/link"])
def test_resources_cannot_escape_the_skill_root(tmp_path, relative, make_symlink):
    root = (tmp_path / "sample-skill").resolve()
    root.mkdir()
    (root / "references").mkdir()
    outside = tmp_path / "outside"
    outside.write_text("private", encoding="utf-8")
    if relative == "references/link":
        make_symlink(root / "references/link", outside)
    with pytest.raises(SkillError):
        resolve_resource(root, relative)


def test_rebound_root_symlink_is_rejected(tmp_path, make_symlink):
    root = (tmp_path / "sample-skill").resolve()
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.md").write_text("private", encoding="utf-8")
    root.rmdir()
    make_symlink(root, outside, directory=True)
    with pytest.raises(SkillError, match="范围"):
        resolve_resource(root, "private.md")
