"""Tests for skill default discovery, including external content roots.

Covers:
- ``scan_skill_root(tmp_path)`` walks a single explicit root and raises on an invalid skill.
- ``load_skill_defaults()`` (no args) layers base + framework + extension roots.
- Name collision between framework and extension keeps the framework version;
  name collision between base and framework keeps the base version.
- Folder name (not frontmatter) is the canonical skill identifier.
- Numeric ``N-`` prefixes on folder names are stripped.
"""

from __future__ import annotations

from pathlib import Path
import re

import pytest

from agentflow_core import content_paths
from tests.fixtures.skills import build_skill_default


def _write_skill(dir_path: Path, folder_name: str, description: str, body: str = "Body text.") -> None:
    """Create a minimal valid SKILL.md fixture under ``dir_path/<folder_name>/``."""
    skill_dir = dir_path / folder_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\ndescription: {description}\n---\n{body}\n",
        encoding="utf-8",
    )


def _spy_on_warnings(monkeypatch, module) -> list[str]:
    captured: list[str] = []
    original_warning = module.logger.warning
    original_error = module.logger.error

    def spy(msg, *args, **kwargs):
        captured.append(msg)
        return original_warning(msg, *args, **kwargs)

    monkeypatch.setattr(module.logger, "warning", spy)

    def error_spy(msg, *args, **kwargs):
        captured.append(msg)
        return original_error(msg, *args, **kwargs)

    monkeypatch.setattr(module.logger, "error", error_spy)
    return captured


class TestExplicitRoot:
    def test_name_comes_from_folder_not_frontmatter(self, tmp_path: Path):
        _write_skill(tmp_path, "folder-is-name", "Name must come from folder.")

        from agentflow_core.skills.defaults import scan_skill_root

        skills = scan_skill_root(tmp_path)
        assert [s.name for s in skills] == ["folder-is-name"]

    def test_numeric_prefix_is_stripped_from_name(self, tmp_path: Path):
        _write_skill(tmp_path, "10-ordered-skill", "Numeric prefix is stripped.")

        from agentflow_core.skills.defaults import scan_skill_root

        skills = scan_skill_root(tmp_path)
        assert [s.name for s in skills] == ["ordered-skill"]

    def test_required_tools_metadata_is_persisted_in_defaults(self, tmp_path: Path):
        skill_dir = tmp_path / "audio-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Audio guidance\nrequired_tools:\n  - create_podcast_episode\n---\nBody.\n",
            encoding="utf-8",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        [skill] = scan_skill_root(tmp_path)
        assert skill.required_tools == ("create_podcast_episode",)

    def test_requires_any_tools_is_preserved_without_runtime_requirements(self, tmp_path: Path):
        skill_dir = tmp_path / "visual-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Visual guidance\nrequires_any_tools:\n"
            "  - create_html_canvas\n  - create_motion_html_canvas\n---\nBody.\n",
            encoding="utf-8",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        [skill] = scan_skill_root(tmp_path)
        assert skill.frontmatter == {"requires_any_tools": ["create_html_canvas", "create_motion_html_canvas"]}
        assert skill.required_tools == ()

    def test_requires_tools_is_preserved_without_runtime_requirements(self, tmp_path: Path):
        skill_dir = tmp_path / "legacy-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Legacy guidance\nrequires_tools:\n  - create_podcast_episode\n---\nBody.\n",
            encoding="utf-8",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        [skill] = scan_skill_root(tmp_path)
        assert skill.frontmatter == {"requires_tools": ["create_podcast_episode"]}
        assert skill.required_tools == ()

    def test_folder_name_must_match_the_exact_contract(self, tmp_path: Path):
        decomposed = "café-skill"  # "café-skill" with combining acute
        _write_skill(tmp_path, decomposed, "NFKC stability.")

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match="lowercase alphanumeric"):
            scan_skill_root(tmp_path)

    def test_underscore_folders_are_skipped(self, tmp_path: Path):
        _write_skill(tmp_path, "real-skill", "Real.")
        _write_skill(tmp_path, "_template", "Template copy-starting-point.")

        from agentflow_core.skills.defaults import scan_skill_root

        skills = scan_skill_root(tmp_path)
        names = {s.name for s in skills}
        assert "real-skill" in names
        assert "_template" not in names

    def test_nonexistent_root_returns_empty_without_raising(self, tmp_path: Path):
        from agentflow_core.skills.defaults import scan_skill_root

        assert scan_skill_root(tmp_path / "does_not_exist") == []

    def test_invalid_skill_raises(self, tmp_path: Path):
        _write_skill(tmp_path, "bad-skill", "")

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match="description"):
            scan_skill_root(tmp_path)

    def test_explicit_null_tags_are_rejected(self, tmp_path: Path):
        skill_dir = tmp_path / "bad-tags"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Invalid tags.\ntags: null\n---\nBody.\n",
            encoding="utf-8",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match="tags: Input should be a valid list"):
            scan_skill_root(tmp_path)

    def test_canonical_filename_is_case_sensitive(self, tmp_path: Path):
        skill_dir = tmp_path / "lowercase-file"
        skill_dir.mkdir()
        (skill_dir / "skill.md").write_text(
            "---\ndescription: Lowercase filename.\n---\nBody.\n",
            encoding="utf-8",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match="Missing SKILL.md"):
            scan_skill_root(tmp_path)


def test_podcast_skill_requires_only_the_authored_podcast_artifact():
    from agentflow_core.skills import defaults as skill_defaults_module
    from agentflow_core.skills.defaults import scan_skill_root

    skills = {skill.name: skill for skill in scan_skill_root(skill_defaults_module.default_skills_root())}

    assert skills["podcast-production"].required_tools == ()
    assert skills["podcast-production"].required_artifacts == ("podcast_episode",)


class TestContentRoots:
    def test_distinct_extension_skill_sources_fail_instead_of_dropping_the_second(self, monkeypatch, tmp_path):
        from agentflow_core.content_sources import ContentCollisionError
        from agentflow_core.skills import defaults

        roots = [tmp_path / "first", tmp_path / "second"]
        for root, body in zip(roots, ("First body.", "Second body."), strict=True):
            _write_skill(root, "collision-skill", "Fixture.", body=body)
        enabled = [roots[0]]
        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: ())
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: enabled)
        monkeypatch.setattr(defaults, "default_skills_root", lambda: tmp_path / "empty")
        first = defaults.load_skill_defaults()
        assert defaults.load_skill_defaults() == first
        enabled.append(roots[1])
        with pytest.raises(ContentCollisionError, match="Duplicate extension skill 'collision-skill'"):
            defaults.load_skill_defaults()
        assert first[0].body == "First body."
        enabled.pop()
        duplicate = roots[0] / "01-collision-skill"
        duplicate.mkdir()
        (duplicate / "SKILL.md").write_text((roots[0] / "collision-skill" / "SKILL.md").read_text(), encoding="utf-8")
        defaults.clear_skill_defaults_cache()
        with pytest.raises(ValueError, match="Duplicate skill name 'collision-skill'"):
            defaults.load_skill_defaults()

    def test_default_call_unions_framework_and_extension(self, monkeypatch, tmp_path: Path):
        extension_root = tmp_path / "extension" / "skills"
        _write_skill(extension_root, "extension-unique-skill", "A skill the extension shipped.")

        from agentflow_core.skills.defaults import load_skill_defaults

        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert "extension-unique-skill" in names, "Extension skill should appear in the default (no-arg) load"

    def test_framework_wins_on_extension_name_collision(self, monkeypatch, tmp_path: Path):
        from agentflow_core.skills import defaults as skill_defaults_module
        from agentflow_core.skills.defaults import load_skill_defaults, skill_id_for

        framework_skill = build_skill_default(
            id=skill_id_for("shared-name"),
            name="shared-name",
            description="Framework version.",
            body="Framework body.",
        )

        extension_root = tmp_path / "extension" / "skills"
        _write_skill(extension_root, "shared-name", "Extension attempt to shadow.", body="Extension body.")

        monkeypatch.setattr(
            skill_defaults_module,
            "scan_skill_root",
            lambda base: (
                [framework_skill]
                if base == skill_defaults_module.default_skills_root()
                else [
                    build_skill_default(
                        id=skill_id_for("shared-name"),
                        name="shared-name",
                        description="Extension attempt to shadow.",
                        body="Extension body.",
                    )
                ]
                if base == extension_root
                else []
            ),
        )
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [extension_root])

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        skills = load_skill_defaults()

        shared = [s for s in skills if s.name == "shared-name"]
        assert len(shared) == 1, "Shadowed skill should not appear twice"
        assert shared[0].body == "Framework body.", "Framework version must win"
        assert any("shadows an earlier framework skill" in m for m in warnings), (
            f"Expected shadow WARN, got: {warnings}"
        )

    def test_base_wins_on_framework_name_collision(self, monkeypatch, tmp_path: Path):
        from agentflow_core.skills import defaults as skill_defaults_module
        from agentflow_core.skills.defaults import load_skill_defaults, scan_skill_root

        roots = {layer: tmp_path / layer / "skills" for layer in ("base", "framework", "extension")}
        for layer, root in roots.items():
            _write_skill(root, "shared-name", f"{layer} definition.", body=f"{layer} body.")
        _write_skill(roots["extension"], "extension-only", "Additional skill.", body="Additional body.")
        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: [roots["base"]])
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: [roots["extension"]])
        monkeypatch.setattr(skill_defaults_module, "default_skills_root", lambda: roots["framework"])
        scans = []

        def counted_scan(root):
            scans.append(root)
            return scan_skill_root(root)

        monkeypatch.setattr(skill_defaults_module, "scan_skill_root", counted_scan)
        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        for _ in range(2):
            skills = load_skill_defaults()
            assert {skill.name: skill.body for skill in skills} == {
                "shared-name": "base body.",
                "extension-only": "Additional body.",
            }
        assert scans == [roots["base"], roots["framework"], roots["extension"]]
        assert len([warning for warning in warnings if "shadows an earlier base skill" in warning]) == 2

    def test_multiple_extension_roots_are_unioned(self, monkeypatch, tmp_path: Path):
        root_a = tmp_path / "a" / "skills"
        root_b = tmp_path / "b" / "skills"
        _write_skill(root_a, "skill-from-a", "First extension root.")
        _write_skill(root_b, "skill-from-b", "Second extension root.")

        from agentflow_core.skills.defaults import load_skill_defaults

        monkeypatch.setattr(
            content_paths,
            "extension_content_roots",
            lambda _kind: [root_a, root_b],
        )

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert {"skill-from-a", "skill-from-b"} <= names

    def test_no_external_roots_matches_framework_only(self, monkeypatch):
        from agentflow_core.skills import defaults as skill_defaults_module
        from agentflow_core.skills.defaults import load_skill_defaults, scan_skill_root

        monkeypatch.setattr(content_paths, "base_content_roots", lambda _kind: ())
        monkeypatch.setattr(content_paths, "extension_content_roots", lambda _kind: ())
        monkeypatch.setattr("agentflow_core.content_sources.first_party.default_content_roots", lambda: ())

        framework_only = scan_skill_root(skill_defaults_module.default_skills_root())
        default_call = load_skill_defaults()

        assert {s.name for s in framework_only} == {s.name for s in default_call}


@pytest.mark.parametrize(
    ("folder_name", "frontmatter", "body"),
    [
        ("Bad-Case", "description: Uppercase folder.", "Body"),
        ("ok-folder", "name: something\ndescription: Has redundant name.", "Body"),
        ("ok-folder", "agents: [MainAgent]", "Body"),
    ],
    ids=["uppercase-folder", "frontmatter-name-rejected", "missing-description"],
)
def test_invalid_skill_fails_discovery(tmp_path: Path, folder_name: str, frontmatter: str, body: str):
    skill_dir = tmp_path / folder_name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")

    from agentflow_core.skills.defaults import scan_skill_root

    with pytest.raises(ValueError):
        scan_skill_root(tmp_path)


def _write_skill_with_frontmatter(dir_path: Path, folder_name: str, frontmatter_body: str) -> None:
    """Write a SKILL.md with arbitrary frontmatter — no defaults injected."""
    skill_dir = dir_path / folder_name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\n{frontmatter_body}\n---\nBody.\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("frontmatter_agents", "expected_substring"),
    [
        ("agents: MainAgent", "agents must be list[str] | None"),
        ("agents: [' MainAgent']", "leading or trailing whitespace"),
        ("agents: [MainAgent, MainAgent]", "duplicate agents entry 'MainAgent'"),
    ],
)
def test_invalid_skill_agents_are_rejected(tmp_path: Path, frontmatter_agents: str, expected_substring: str):
    _write_skill_with_frontmatter(
        tmp_path,
        "bad-agents-skill",
        f"description: Bad agents.\n{frontmatter_agents}",
    )

    from agentflow_core.skills.defaults import scan_skill_root

    with pytest.raises(ValueError, match=re.escape(expected_substring)):
        scan_skill_root(tmp_path)


def test_padded_skill_description_is_rejected(tmp_path: Path):
    _write_skill_with_frontmatter(
        tmp_path,
        "padded-description-skill",
        "description: ' Padded description '\ntags: []",
    )

    from agentflow_core.skills.defaults import scan_skill_root

    with pytest.raises(ValueError, match=re.escape("description cannot contain leading or trailing whitespace")):
        scan_skill_root(tmp_path)


class TestTagsField:
    """Tags are an opt-in list of kebab-case labels for filter / grouping."""

    def test_absent_defaults_to_empty_list(self, tmp_path: Path):
        _write_skill(tmp_path, "no-tags-skill", "No tags declared.")

        from agentflow_core.skills.defaults import scan_skill_root

        [skill] = scan_skill_root(tmp_path)
        assert skill.tags == (), "Skills without a tags field should default to ()"

    def test_explicit_empty_list_stays_empty(self, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "empty-tags-skill",
            "description: Explicit empty.\ntags: []",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        [skill] = scan_skill_root(tmp_path)
        assert skill.tags == ()

    def test_valid_tags_round_trip(self, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "tagged-skill",
            "description: Has tags.\ntags:\n  - email\n  - drafting\n  - agent-playbook",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        [skill] = scan_skill_root(tmp_path)
        assert skill.tags == ("email", "drafting", "agent-playbook")

    def test_duplicate_tags_reject_skill(self, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "dup-tags-skill",
            "description: Dup tags.\ntags:\n  - email\n  - email\n  - drafting",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match=re.escape("Duplicate tag 'email'")):
            scan_skill_root(tmp_path)

    def test_whitespace_tags_reject_skill(self, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "whitespace-tags-skill",
            "description: Whitespace.\ntags:\n  - '  email  '\n  - 'drafting'",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match=re.escape("cannot contain surrounding whitespace")):
            scan_skill_root(tmp_path)

    @pytest.mark.parametrize(
        ("frontmatter_tags", "expected_substring"),
        [
            ("tags: not-a-list", "valid list"),
            ("tags: [Bad-Case]", "lowercase alphanumeric"),
            ("tags: [has_underscore]", "lowercase alphanumeric"),
            ("tags: ['-leading']", "lowercase alphanumeric"),
            ("tags: ['trailing-']", "lowercase alphanumeric"),
            ("tags: ['double--hyphen']", "lowercase alphanumeric"),
            ("tags: ['has space']", "lowercase alphanumeric"),
            ("tags: ['']", "non-empty"),
            ("tags: [123]", "valid string"),
        ],
        ids=[
            "non-list",
            "uppercase",
            "underscore",
            "leading-hyphen",
            "trailing-hyphen",
            "double-hyphen",
            "space",
            "empty-string",
            "non-string",
        ],
    )
    def test_invalid_tags_reject_skill(self, tmp_path: Path, frontmatter_tags: str, expected_substring: str):
        _write_skill_with_frontmatter(
            tmp_path,
            "bad-tags-skill",
            f"description: Bad tags.\n{frontmatter_tags}",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match=re.escape(expected_substring)):
            scan_skill_root(tmp_path)

    def test_too_many_tags_rejected(self, tmp_path: Path):
        from agentflow_core.skills.validation import MAX_TAGS_PER_SKILL

        too_many = "\n".join(f"  - tag-{i}" for i in range(MAX_TAGS_PER_SKILL + 1))
        _write_skill_with_frontmatter(
            tmp_path,
            "too-many-tags-skill",
            f"description: Too many tags.\ntags:\n{too_many}",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match=re.escape(f"At most {MAX_TAGS_PER_SKILL} tags allowed")):
            scan_skill_root(tmp_path)

    def test_too_long_tag_rejected(self, tmp_path: Path):
        from agentflow_core.skills.validation import MAX_SKILL_TAG_LENGTH

        long_tag = "a" * (MAX_SKILL_TAG_LENGTH + 1)
        _write_skill_with_frontmatter(
            tmp_path,
            "long-tag-skill",
            f"description: Long tag.\ntags:\n  - {long_tag}",
        )

        from agentflow_core.skills.defaults import scan_skill_root

        with pytest.raises(ValueError, match=re.escape(f"exceeds {MAX_SKILL_TAG_LENGTH} chars")):
            scan_skill_root(tmp_path)

    def test_unknown_frontmatter_is_preserved_with_warning_alongside_tags(self, monkeypatch, tmp_path: Path):
        """Vendor metadata survives discovery without changing runtime fields."""
        _write_skill_with_frontmatter(
            tmp_path,
            "extra-key-skill",
            "description: Extra key.\ntags:\n  - ok\nfoo: bar",
        )

        from agentflow_core.skills import defaults as skill_defaults_module
        from agentflow_core.skills.defaults import scan_skill_root

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        [skill] = scan_skill_root(tmp_path)
        assert skill.frontmatter == {"foo": "bar"}
        assert skill.tags == ("ok",)
        assert any("without applying them: ['foo']" in message for message in warnings)


class TestShippedSkillRuntimeCatalog:
    def test_html_template_registry_is_discoverable(self):
        from agentflow_core.skills.defaults import default_skills_root, scan_skill_root

        skills = scan_skill_root(default_skills_root())
        skill = next(s for s in skills if s.name == "html-template-registry")
        template_files = sorted(path for path in skill.files if path.startswith("templates/") and path.endswith(".md"))

        assert skill.default_agents == ("MainAgent",)
        assert "artifact" in skill.tags
        assert "templates/index.md" in skill.files
        assert "templates/neo-grid-bold.md" in skill.files
        assert "source-templates/neo-grid-bold/template.html" in skill.files
        assert "source-templates/pin-and-paper/styles.css" in skill.files
        assert "<!doctype html>" in skill.files["source-templates/neo-grid-bold/template.html"]
        assert "source-license.md" in skill.files
        assert len([path for path in template_files if path != "templates/index.md"]) == 32
        assert len([path for path in skill.files if path.endswith("/template.html")]) == 32

    def test_customer_agent_playbooks_are_not_shipped_as_on_demand_skills(self):
        from agentflow_core.skills.defaults import default_skills_root, scan_skill_root

        skills = scan_skill_root(default_skills_root())
        by_name = {skill.name: skill for skill in skills}

        assert "tasks-agent-playbook" not in by_name
        assert "records-agent-playbook" not in by_name
        assert [name for name, skill in by_name.items() if "agent-playbook" in skill.tags] == []
