"""Tests for framework.skills.registry — skill discovery, validation, and loading."""

import textwrap

import pytest

from framework.skills.registry import SkillRegistry


@pytest.fixture
def registry():
    return SkillRegistry()


@pytest.fixture
def skill_dir(tmp_path):
    """Create a valid skill directory with SKILL.md."""
    d = tmp_path / "my-skill"
    d.mkdir()
    (d / "SKILL.md").write_text(
        textwrap.dedent("""\
        ---
        name: my-skill
        description: A test skill for unit testing.
        agents:
          - MainAgent
        ---

        # My Skill

        Do the thing.
    """)
    )
    return d


def _make_skill(tmp_path, name, description="A test skill.", agents=None, extra_fields=None, body="# Body"):
    """Helper to create a skill directory with given metadata."""
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    fm = {"name": name, "description": description}
    if agents is not None:
        fm["agents"] = agents
    if extra_fields:
        fm.update(extra_fields)

    import yaml

    content = f"---\n{yaml.dump(fm, default_flow_style=False)}---\n\n{body}"
    (d / "SKILL.md").write_text(content)
    return d


class TestDiscovery:
    def test_discovers_valid_skill(self, registry, tmp_path, skill_dir):
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 1
        assert registry.get_skill("my-skill") is not None

    def test_skips_missing_directory(self, registry, tmp_path):
        registry.discover([tmp_path / "nonexistent"])
        assert len(registry.get_catalog()) == 0

    def test_skips_invalid_skill(self, registry, tmp_path):
        d = tmp_path / "bad-skill"
        d.mkdir()
        (d / "SKILL.md").write_text("no frontmatter here")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_skips_missing_skill_md(self, registry, tmp_path):
        d = tmp_path / "empty-dir"
        d.mkdir()
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_discovers_multiple_skills(self, registry, tmp_path):
        _make_skill(tmp_path, "alpha")
        _make_skill(tmp_path, "beta")
        _make_skill(tmp_path, "gamma")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 3

    def test_duplicate_name_keeps_first(self, registry, tmp_path):
        dir1 = tmp_path / "dir1"
        dir1.mkdir()
        _make_skill(dir1, "my-skill", description="First")
        dir2 = tmp_path / "dir2"
        dir2.mkdir()
        _make_skill(dir2, "my-skill", description="Second")
        registry.discover([dir1, dir2])
        skill = registry.get_skill("my-skill")
        assert skill is not None
        assert skill.description == "First"

    def test_case_insensitive_skill_md(self, registry, tmp_path):
        d = tmp_path / "lower"
        d.mkdir()
        (d / "skill.md").write_text("---\nname: lower\ndescription: lowercase file\n---\n\n# Body")
        registry.discover([tmp_path])
        assert registry.get_skill("lower") is not None


class TestCatalog:
    def test_catalog_sorted_by_name(self, registry, tmp_path):
        _make_skill(tmp_path, "zebra")
        _make_skill(tmp_path, "alpha")
        _make_skill(tmp_path, "middle")
        registry.discover([tmp_path])
        names = [s.name for s in registry.get_catalog()]
        assert names == ["alpha", "middle", "zebra"]

    def test_catalog_filters_by_agent(self, registry, tmp_path):
        _make_skill(tmp_path, "for-main", agents=["MainAgent"])
        _make_skill(tmp_path, "for-email", agents=["EmailsAgent"])
        _make_skill(tmp_path, "for-all")  # no agents = available to all
        registry.discover([tmp_path])
        main_skills = registry.get_catalog(agent_name="MainAgent")
        names = [s.name for s in main_skills]
        assert "for-main" in names
        assert "for-all" in names
        assert "for-email" not in names

    def test_catalog_no_filter_returns_all(self, registry, tmp_path):
        _make_skill(tmp_path, "skill-a", agents=["MainAgent"])
        _make_skill(tmp_path, "skill-b", agents=["EmailsAgent"])
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 2


class TestLoadContent:
    def test_load_body(self, registry, tmp_path, skill_dir):
        registry.discover([tmp_path])
        content = registry.load_content("my-skill")
        assert "# My Skill" in content

    def test_load_support_file(self, registry, tmp_path, skill_dir):
        (skill_dir / "reference.md").write_text("Reference content here")
        registry.discover([tmp_path])
        content = registry.load_content("my-skill", file_path="reference.md")
        assert "Reference content here" in content

    def test_load_nonexistent_skill_raises(self, registry):
        with pytest.raises(ValueError, match="not found"):
            registry.load_content("nonexistent")

    def test_load_absolute_path_raises(self, registry, tmp_path, skill_dir):
        registry.discover([tmp_path])
        with pytest.raises(ValueError, match="must be relative"):
            registry.load_content("my-skill", file_path="/etc/passwd")

    def test_load_path_traversal_raises(self, registry, tmp_path, skill_dir):
        registry.discover([tmp_path])
        with pytest.raises(ValueError, match="escapes skill root"):
            registry.load_content("my-skill", file_path="../../etc/passwd")

    def test_load_missing_file_raises(self, registry, tmp_path, skill_dir):
        registry.discover([tmp_path])
        with pytest.raises(ValueError, match="not found"):
            registry.load_content("my-skill", file_path="nonexistent.md")


class TestValidation:
    def test_rejects_uppercase_name(self, registry, tmp_path):
        _make_skill(tmp_path, "My-Skill")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_name_starting_with_hyphen(self, registry, tmp_path):
        _make_skill(tmp_path, "-bad-name")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_name_ending_with_hyphen(self, registry, tmp_path):
        _make_skill(tmp_path, "bad-name-")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_consecutive_hyphens(self, registry, tmp_path):
        _make_skill(tmp_path, "bad--name")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_name_with_spaces(self, registry, tmp_path):
        d = tmp_path / "bad name"
        d.mkdir()
        (d / "SKILL.md").write_text("---\nname: bad name\ndescription: test\n---\n\n# Body")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_name_mismatch_with_directory(self, registry, tmp_path):
        d = tmp_path / "actual-dir"
        d.mkdir()
        (d / "SKILL.md").write_text("---\nname: different-name\ndescription: test\n---\n\n# Body")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_missing_description(self, registry, tmp_path):
        d = tmp_path / "no-desc"
        d.mkdir()
        (d / "SKILL.md").write_text("---\nname: no-desc\n---\n\n# Body")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_extra_frontmatter_fields(self, registry, tmp_path):
        _make_skill(tmp_path, "extras", extra_fields={"unknown_field": "value"})
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_name_exceeding_max_length(self, registry, tmp_path):
        long_name = "a" * 65
        _make_skill(tmp_path, long_name)
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0

    def test_rejects_agents_as_string(self, registry, tmp_path):
        d = tmp_path / "bad-agents"
        d.mkdir()
        (d / "SKILL.md").write_text("---\nname: bad-agents\ndescription: test\nagents: MainAgent\n---\n\n# Body")
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 0


class TestClear:
    def test_clear_removes_all_skills(self, registry, tmp_path, skill_dir):
        registry.discover([tmp_path])
        assert len(registry.get_catalog()) == 1
        registry.clear()
        assert len(registry.get_catalog()) == 0


class TestBOMHandling:
    def test_bom_stripped_from_skill_md(self, registry, tmp_path):
        d = tmp_path / "bom-skill"
        d.mkdir()
        content = "\ufeff---\nname: bom-skill\ndescription: Has BOM\n---\n\n# Body"
        (d / "SKILL.md").write_text(content, encoding="utf-8")
        registry.discover([tmp_path])
        assert registry.get_skill("bom-skill") is not None
