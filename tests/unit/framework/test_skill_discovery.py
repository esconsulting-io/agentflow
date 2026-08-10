"""Tests for skill default discovery, including external content roots.

Covers:
- ``load_skill_defaults(root=tmp_path)`` walks a single explicit root.
- ``load_skill_defaults()`` (no args) layers base + framework + extension roots.
- Name collision between framework and extension keeps the framework version;
  name collision between base and framework keeps the base version.
- Folder name (not frontmatter) is the canonical skill identifier.
- Numeric ``N-`` prefixes on folder names are stripped.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import re

from croniter import croniter
import pytest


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


def _spy_on_errors(monkeypatch, module) -> list[str]:
    captured: list[str] = []
    original = module.logger.error

    def spy(msg, *args, **kwargs):
        captured.append(msg)
        return original(msg, *args, **kwargs)

    monkeypatch.setattr(module.logger, "error", spy)
    return captured


class TestExplicitRoot:
    def test_single_root_scan(self, tmp_path: Path):
        _write_skill(tmp_path, "standalone-skill", "A skill in an explicit root.")

        from framework.skills.defaults import load_skill_defaults

        skills = load_skill_defaults(root=tmp_path)
        names = {s.name for s in skills}
        assert "standalone-skill" in names

    def test_name_comes_from_folder_not_frontmatter(self, tmp_path: Path):
        _write_skill(tmp_path, "folder-is-name", "Name must come from folder.")

        from framework.skills.defaults import load_skill_defaults

        skills = load_skill_defaults(root=tmp_path)
        assert [s.name for s in skills] == ["folder-is-name"]

    def test_numeric_prefix_is_stripped_from_name(self, tmp_path: Path):
        _write_skill(tmp_path, "10-ordered-skill", "Numeric prefix is stripped.")

        from framework.skills.defaults import load_skill_defaults

        skills = load_skill_defaults(root=tmp_path)
        assert [s.name for s in skills] == ["ordered-skill"]

    def test_required_tools_metadata_is_persisted_in_defaults(self, tmp_path: Path):
        skill_dir = tmp_path / "audio-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Audio guidance\nrequired_tools:\n  - create_podcast_episode\n---\nBody.\n",
            encoding="utf-8",
        )

        from framework.skills.defaults import load_skill_defaults

        [skill] = load_skill_defaults(root=tmp_path, strict=True)
        assert skill.required_tools == ["create_podcast_episode"]

    def test_requires_any_tools_field_is_rejected_as_unknown_frontmatter(self, tmp_path: Path):
        skill_dir = tmp_path / "visual-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Visual guidance\nrequires_any_tools:\n"
            "  - create_html_canvas\n  - create_motion_html_canvas\n---\nBody.\n",
            encoding="utf-8",
        )

        from framework.skills.defaults import load_skill_defaults

        with pytest.raises(ValueError, match="Unexpected frontmatter fields.*requires_any_tools"):
            load_skill_defaults(root=tmp_path, strict=True)

    def test_legacy_requires_tools_verb_key_is_rejected_as_unknown_frontmatter(self, tmp_path: Path):
        skill_dir = tmp_path / "legacy-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Legacy guidance\nrequires_tools:\n  - create_podcast_episode\n---\nBody.\n",
            encoding="utf-8",
        )

        from framework.skills.defaults import load_skill_defaults

        with pytest.raises(ValueError, match="Unexpected frontmatter fields.*requires_tools"):
            load_skill_defaults(root=tmp_path, strict=True)

    def test_folder_name_must_match_the_exact_contract(self, tmp_path: Path):
        decomposed = "café-skill"  # "café-skill" with combining acute
        _write_skill(tmp_path, decomposed, "NFKC stability.")

        from framework.skills.defaults import load_skill_defaults

        with pytest.raises(ValueError, match="lowercase alphanumeric"):
            load_skill_defaults(root=tmp_path, strict=True)

    def test_underscore_folders_are_skipped(self, tmp_path: Path):
        _write_skill(tmp_path, "real-skill", "Real.")
        _write_skill(tmp_path, "_template", "Template copy-starting-point.")

        from framework.skills.defaults import load_skill_defaults

        skills = load_skill_defaults(root=tmp_path)
        names = {s.name for s in skills}
        assert "real-skill" in names
        assert "_template" not in names

    def test_nonexistent_root_returns_empty_without_raising(self, tmp_path: Path):
        from framework.skills.defaults import load_skill_defaults

        assert load_skill_defaults(root=tmp_path / "does_not_exist") == []

    def test_strict_raises_on_invalid_skill(self, tmp_path: Path):
        _write_skill(tmp_path, "bad-skill", "")

        from framework.skills.defaults import load_skill_defaults

        with pytest.raises(ValueError, match="description"):
            load_skill_defaults(root=tmp_path, strict=True)

    def test_strict_rejects_explicit_null_tags(self, tmp_path: Path):
        skill_dir = tmp_path / "bad-tags"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\ndescription: Invalid tags.\ntags: null\n---\nBody.\n",
            encoding="utf-8",
        )

        from framework.skills.defaults import load_skill_defaults

        with pytest.raises(ValueError, match="Field 'tags' must be a list"):
            load_skill_defaults(root=tmp_path, strict=True)

    def test_canonical_filename_is_case_sensitive(self, tmp_path: Path):
        skill_dir = tmp_path / "lowercase-file"
        skill_dir.mkdir()
        (skill_dir / "skill.md").write_text(
            "---\ndescription: Lowercase filename.\n---\nBody.\n",
            encoding="utf-8",
        )

        from framework.skills.defaults import load_skill_defaults

        with pytest.raises(ValueError, match="Missing SKILL.md"):
            load_skill_defaults(root=tmp_path, strict=True)

    @pytest.mark.asyncio
    async def test_get_skill_prefers_name_before_id_without_or_limit_lookup(self):
        from framework.skills import get_skill

        uuid_like = "11111111-2222-3333-4444-555555555555"
        name_row = (
            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            uuid_like,
            "Name match",
            "Body",
            [],
            [],
            True,
            None,
            None,
            None,
        )
        id_row = (
            uuid_like,
            "id-match",
            "ID match",
            "Body",
            [],
            [],
            True,
            None,
            None,
            None,
        )

        class _Result:
            def __init__(self, row):
                self._row = row

            def first(self):
                return self._row

        class _Session:
            def __init__(self):
                self.predicates: list[str] = []

            async def execute(self, statement, _params):
                sql = str(statement)
                if "name = :v" in sql:
                    self.predicates.append("name")
                    return _Result(name_row)
                if "id::text = :v" in sql:
                    self.predicates.append("id")
                    return _Result(id_row)
                raise AssertionError(f"Unexpected SQL: {sql}")

        session = _Session()

        class _DB:
            @staticmethod
            @asynccontextmanager
            async def async_session_factory():
                yield session

        skill = await get_skill(_DB(), uuid_like, include_disabled=True)

        assert skill is not None
        assert skill.name == uuid_like
        assert skill.description == "Name match"
        assert session.predicates == ["name"]


def test_goal_management_skill_is_shipped_for_main_agent():
    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    skills = {skill.name: skill for skill in load_skill_defaults(root=skill_defaults_module._default_skills_root())}
    skill = skills["goal-management"]

    assert skill.default_agents == ["MainAgent"]
    assert "longer-running" in skill.body
    assert {
        "references/framework.md",
        "examples/outreach-and-scheduling.md",
        "examples/user-review-and-approval.md",
        "examples/research-and-delivery.md",
    } <= set(skill.files)


def test_skill_authoring_skill_is_shipped_for_main_agent():
    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    skills = {skill.name: skill for skill in load_skill_defaults(root=skill_defaults_module._default_skills_root())}
    skill = skills["skill-authoring"]

    assert skill.default_agents == ["MainAgent"]
    assert skill.tags == ["skills", "authoring"]
    assert "draft_skill" in skill.body
    assert "Never persist" in skill.body


def test_podcast_skill_requires_podcast_tool():
    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    skills = {skill.name: skill for skill in load_skill_defaults(root=skill_defaults_module._default_skills_root())}

    assert skills["podcast-production"].required_tools == ["create_podcast_episode"]


class TestContentRoots:
    def test_default_call_unions_framework_and_extension(self, monkeypatch, tmp_path: Path):
        extension_root = tmp_path / "extension" / "skills"
        _write_skill(extension_root, "extension-unique-skill", "A skill the extension shipped.")

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(skill_defaults_module, "extension_skill_roots", lambda: [extension_root])

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert "extension-unique-skill" in names, "Extension skill should appear in the default (no-arg) load"

    def test_framework_wins_on_extension_name_collision(self, monkeypatch, tmp_path: Path):
        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import SkillDefault, load_skill_defaults, skill_id_for

        framework_skill = SkillDefault(
            id=skill_id_for("shared-name"),
            name="shared-name",
            description="Framework version.",
            body="Framework body.",
            default_agents=[],
            files={},
        )

        extension_root = tmp_path / "extension" / "skills"
        _write_skill(extension_root, "shared-name", "Extension attempt to shadow.", body="Extension body.")

        monkeypatch.setattr(
            skill_defaults_module,
            "_scan_skill_root",
            lambda base, *, strict=False: (  # noqa: ARG005 - mirrors loader signature under test
                [framework_skill]
                if base == skill_defaults_module._default_skills_root()
                else [
                    SkillDefault(
                        id=skill_id_for("shared-name"),
                        name="shared-name",
                        description="Extension attempt to shadow.",
                        body="Extension body.",
                        default_agents=[],
                        files={},
                    )
                ]
                if base == extension_root
                else []
            ),
        )
        monkeypatch.setattr(skill_defaults_module, "extension_skill_roots", lambda: [extension_root])

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        skills = load_skill_defaults()

        shared = [s for s in skills if s.name == "shared-name"]
        assert len(shared) == 1, "Shadowed skill should not appear twice"
        assert shared[0].body == "Framework body.", "Framework version must win"
        assert any("shadows a framework skill" in m for m in warnings), f"Expected shadow WARN, got: {warnings}"

    def test_base_wins_on_framework_name_collision(self, monkeypatch, tmp_path: Path):
        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import SkillDefault, load_skill_defaults, skill_id_for

        base_root = tmp_path / "base" / "skills"
        _write_skill(base_root, "shared-name", "Base replacement.", body="Base body.")

        framework_skill = SkillDefault(
            id=skill_id_for("shared-name"),
            name="shared-name",
            description="Framework version.",
            body="Framework body.",
            default_agents=[],
            files={},
        )

        monkeypatch.setattr(
            skill_defaults_module,
            "_scan_skill_root",
            lambda base, *, strict=False: (  # noqa: ARG005 - mirrors loader signature under test
                [
                    SkillDefault(
                        id=skill_id_for("shared-name"),
                        name="shared-name",
                        description="Base replacement.",
                        body="Base body.",
                        default_agents=[],
                        files={},
                    )
                ]
                if base == base_root
                else [framework_skill]
                if base == skill_defaults_module._default_skills_root()
                else []
            ),
        )
        monkeypatch.setattr(skill_defaults_module, "base_skill_roots", lambda: [base_root])

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        skills = load_skill_defaults()

        shared = [s for s in skills if s.name == "shared-name"]
        assert len(shared) == 1
        assert shared[0].body == "Base body."
        assert any("replaced by base content" in m for m in warnings), f"Expected shadow WARN, got: {warnings}"

    def test_multiple_extension_roots_are_unioned(self, monkeypatch, tmp_path: Path):
        root_a = tmp_path / "a" / "skills"
        root_b = tmp_path / "b" / "skills"
        _write_skill(root_a, "skill-from-a", "First extension root.")
        _write_skill(root_b, "skill-from-b", "Second extension root.")

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(
            skill_defaults_module,
            "extension_skill_roots",
            lambda: [root_a, root_b],
        )

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert {"skill-from-a", "skill-from-b"} <= names

    def test_no_external_roots_matches_framework_only(self, monkeypatch):
        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(skill_defaults_module, "base_skill_roots", list)
        monkeypatch.setattr(skill_defaults_module, "extension_skill_roots", list)

        framework_only = load_skill_defaults(root=skill_defaults_module._default_skills_root())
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
def test_invalid_skill_is_skipped_with_error(
    monkeypatch, tmp_path: Path, folder_name: str, frontmatter: str, body: str
):
    skill_dir = tmp_path / folder_name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")

    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    errors = _spy_on_errors(monkeypatch, skill_defaults_module)
    skills = load_skill_defaults(root=tmp_path)

    assert skills == []
    assert any("Skipping invalid skill default" in m for m in errors)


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
        ("agents: MainAgent", "must be a list"),
        ("agents: [' MainAgent']", "leading or trailing whitespace"),
        ("agents: [MainAgent, MainAgent]", "Duplicate agent 'MainAgent'"),
    ],
)
def test_invalid_skill_agents_are_rejected(
    monkeypatch, tmp_path: Path, frontmatter_agents: str, expected_substring: str
):
    _write_skill_with_frontmatter(
        tmp_path,
        "bad-agents-skill",
        f"description: Bad agents.\n{frontmatter_agents}",
    )

    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
    assert load_skill_defaults(root=tmp_path) == []
    assert any(expected_substring in m for m in warnings), (
        f"Expected a warning containing {expected_substring!r}; got: {warnings}"
    )


def test_padded_skill_description_is_rejected(monkeypatch, tmp_path: Path):
    _write_skill_with_frontmatter(
        tmp_path,
        "padded-description-skill",
        "description: ' Padded description '\ntags: []",
    )

    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
    assert load_skill_defaults(root=tmp_path) == []
    assert any("description cannot contain leading or trailing whitespace" in m for m in warnings)


class TestTagsField:
    """Tags are an opt-in list of kebab-case labels for filter / grouping."""

    def test_absent_defaults_to_empty_list(self, tmp_path: Path):
        _write_skill(tmp_path, "no-tags-skill", "No tags declared.")

        from framework.skills.defaults import load_skill_defaults

        [skill] = load_skill_defaults(root=tmp_path)
        assert skill.tags == [], "Skills without a tags field should default to []"

    def test_explicit_empty_list_stays_empty(self, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "empty-tags-skill",
            "description: Explicit empty.\ntags: []",
        )

        from framework.skills.defaults import load_skill_defaults

        [skill] = load_skill_defaults(root=tmp_path)
        assert skill.tags == []

    def test_valid_tags_round_trip(self, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "tagged-skill",
            "description: Has tags.\ntags:\n  - email\n  - drafting\n  - agent-playbook",
        )

        from framework.skills.defaults import load_skill_defaults

        [skill] = load_skill_defaults(root=tmp_path)
        assert skill.tags == ["email", "drafting", "agent-playbook"]

    def test_duplicate_tags_reject_skill(self, monkeypatch, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "dup-tags-skill",
            "description: Dup tags.\ntags:\n  - email\n  - email\n  - drafting",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any("Duplicate tag 'email'" in m for m in warnings)

    def test_whitespace_tags_reject_skill(self, monkeypatch, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "whitespace-tags-skill",
            "description: Whitespace.\ntags:\n  - '  email  '\n  - 'drafting'",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any("cannot contain surrounding whitespace" in m for m in warnings)

    @pytest.mark.parametrize(
        ("frontmatter_tags", "expected_substring"),
        [
            ("tags: not-a-list", "must be a list"),
            ("tags: [Bad-Case]", "lowercase alphanumeric"),
            ("tags: [has_underscore]", "lowercase alphanumeric"),
            ("tags: ['-leading']", "lowercase alphanumeric"),
            ("tags: ['trailing-']", "lowercase alphanumeric"),
            ("tags: ['double--hyphen']", "lowercase alphanumeric"),
            ("tags: ['has space']", "lowercase alphanumeric"),
            ("tags: ['']", "non-empty"),
            ("tags: [123]", "non-empty"),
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
    def test_invalid_tags_reject_skill(
        self, monkeypatch, tmp_path: Path, frontmatter_tags: str, expected_substring: str
    ):
        _write_skill_with_frontmatter(
            tmp_path,
            "bad-tags-skill",
            f"description: Bad tags.\n{frontmatter_tags}",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any(expected_substring in m for m in warnings), (
            f"Expected a warning containing {expected_substring!r}; got: {warnings}"
        )

    def test_too_many_tags_rejected(self, monkeypatch, tmp_path: Path):
        from framework.skills.validation import MAX_TAGS_PER_SKILL

        too_many = "\n".join(f"  - tag-{i}" for i in range(MAX_TAGS_PER_SKILL + 1))
        _write_skill_with_frontmatter(
            tmp_path,
            "too-many-tags-skill",
            f"description: Too many tags.\ntags:\n{too_many}",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any(f"At most {MAX_TAGS_PER_SKILL} tags allowed" in m for m in warnings)

    def test_too_long_tag_rejected(self, monkeypatch, tmp_path: Path):
        from framework.skills.validation import MAX_TAG_LENGTH

        long_tag = "a" * (MAX_TAG_LENGTH + 1)
        _write_skill_with_frontmatter(
            tmp_path,
            "long-tag-skill",
            f"description: Long tag.\ntags:\n  - {long_tag}",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any(f"exceeds {MAX_TAG_LENGTH} chars" in m for m in warnings)

    def test_unknown_frontmatter_field_still_rejected_alongside_tags(self, monkeypatch, tmp_path: Path):
        """tags is now in ALLOWED_FRONTMATTER_FIELDS but other unknown keys
        must still be rejected — confirms the allowlist didn't widen further."""
        _write_skill_with_frontmatter(
            tmp_path,
            "extra-key-skill",
            "description: Extra key.\ntags:\n  - ok\nfoo: bar",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any("Unexpected frontmatter fields" in m for m in warnings)


class TestEnabledEnvField:
    """enabled_env keeps opt-in demo skills out of normal tenant bootstrap."""

    def test_enabled_env_requires_exact_one(self, monkeypatch, tmp_path: Path):
        _write_skill_with_frontmatter(
            tmp_path,
            "env-gated-skill",
            "description: Env gated.\nenabled_env: DEMO_SKILL_ENABLED\ntags:\n  - demo",
        )

        from framework.skills.defaults import load_skill_defaults

        monkeypatch.delenv("DEMO_SKILL_ENABLED", raising=False)
        assert load_skill_defaults(root=tmp_path) == []

        monkeypatch.setenv("DEMO_SKILL_ENABLED", "true")
        assert load_skill_defaults(root=tmp_path) == []

        monkeypatch.setenv("DEMO_SKILL_ENABLED", "1")
        [skill] = load_skill_defaults(root=tmp_path)
        assert skill.name == "env-gated-skill"
        assert skill.enabled_env == "DEMO_SKILL_ENABLED"

    @pytest.mark.parametrize(
        "enabled_env",
        [
            "enabled_env: demo_skill_enabled",
            "enabled_env: ' DEMO_SKILL_ENABLED'",
            "enabled_env: ''",
            "enabled_env: 123",
        ],
        ids=["lowercase", "padded", "empty", "non-string"],
    )
    def test_invalid_enabled_env_rejects_skill(self, monkeypatch, tmp_path: Path, enabled_env: str):
        _write_skill_with_frontmatter(
            tmp_path,
            "bad-env-skill",
            f"description: Bad env.\n{enabled_env}\ntags:\n  - demo",
        )

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        assert load_skill_defaults(root=tmp_path) == []
        assert any("enabled_env" in m for m in warnings)


class TestShippedSkillsHaveTags:
    """Smoke test against the framework-shipped skills/ directory: every
    framework-shipped SKILL.md must declare at least one tag, so the
    populated set in this PR doesn't silently regress.
    """

    def test_every_framework_skill_has_at_least_one_tag(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        skills = load_skill_defaults(root=_default_skills_root())
        untagged = sorted(s.name for s in skills if not s.tags)
        assert untagged == [], f"Framework skills missing tags: {untagged}"

    def test_framework_skills_do_not_reference_extension_owned_research_tools(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        extension_tools = {
            "get_company_news_newsapi",
            "get_company_filings_sec",
            "get_company_technology_stack",
            "search_company_job_postings",
            "search_company_opencorporates",
            "search_company_reddit",
            "search_company_x_mentions",
        }
        skills = load_skill_defaults(root=_default_skills_root())
        references = {
            tool_name
            for skill in skills
            for tool_name in re.findall(r"`([a-zA-Z_][a-zA-Z0-9_]*)\(", skill.body)
            if tool_name in extension_tools
        }

        assert references == set()

    def test_html_template_registry_is_discoverable(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        skills = load_skill_defaults(root=_default_skills_root())
        skill = next(s for s in skills if s.name == "html-template-registry")
        template_files = sorted(path for path in skill.files if path.startswith("templates/") and path.endswith(".md"))

        assert skill.default_agents == ["MainAgent"]
        assert "artifact" in skill.tags
        assert "templates/index.md" in skill.files
        assert "templates/neo-grid-bold.md" in skill.files
        assert "source-templates/neo-grid-bold/template.html" in skill.files
        assert "source-templates/pin-and-paper/styles.css" in skill.files
        assert "source-templates/neo-grid-bold/template.html.gz.b64" not in skill.files
        assert "<!doctype html>" in skill.files["source-templates/neo-grid-bold/template.html"]
        assert "source-license.md" in skill.files
        assert len([path for path in template_files if path != "templates/index.md"]) == 32
        assert len([path for path in skill.files if path.endswith("/template.html")]) == 32
        assert "create_html_canvas" in skill.body
        assert "create_motion_html_canvas" in skill.body

    def test_tool_specific_skills_keep_absence_paths(self, monkeypatch):
        monkeypatch.setenv("ATSCALE_DEMO_ENABLED", "1")
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        by_name = {skill.name: skill for skill in load_skill_defaults(root=_default_skills_root(), strict=True)}

        assert "if `html_canvas` is in the artifact catalog" in by_name["html-canvas"].body
        assert "if `motion_html_canvas` is in the artifact catalog" in by_name["motion-html-canvas"].body
        body = by_name["atscale-bmw-plant-health-check"].body
        assert (
            "requires `execute_atscale_query`, `validate_atscale_query`, `forecast_plant_metrics`, `search_web`" in body
        )
        assert "do not produce a partial report" in body

    def test_email_drafting_skill_binds_to_main_and_emails_agents(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        skills = load_skill_defaults(root=_default_skills_root(), strict=True)
        by_name = {skill.name: skill for skill in skills}

        assert by_name["email-drafting"].default_agents == ["MainAgent", "EmailsAgent"]

    def test_workflow_authoring_skill_metadata_and_references(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        skills = load_skill_defaults(root=_default_skills_root(), strict=True)
        workflow_authoring = next(skill for skill in skills if skill.name == "workflow-authoring")

        assert workflow_authoring.default_agents == ["MainAgent"]
        assert workflow_authoring.tags == ["workflows", "automations", "authoring"]
        assert workflow_authoring.required_tools == [
            "create_automation",
            "delete_automation",
            "get_automation",
            "launch_automation",
            "list_automation_events",
            "list_automations",
            "pause_automation",
            "resume_automation",
            "run_automation_now",
            "update_automation",
        ]
        assert sorted(workflow_authoring.files) == [
            "references/agent-playbooks.md",
            "references/event-triggers.md",
            "references/recurring-triggers.md",
            "references/workflow-model.md",
        ]

    def test_workflow_authoring_recurring_examples_are_canonical_cron(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        skills = load_skill_defaults(root=_default_skills_root(), strict=True)
        workflow_authoring = next(skill for skill in skills if skill.name == "workflow-authoring")
        recurring_reference = workflow_authoring.files["references/recurring-triggers.md"]
        examples = re.findall(r"^\|[^|]+\| `([^`]+)` \|$", recurring_reference, flags=re.MULTILINE)

        assert examples, "Recurring trigger guidance must include executable cron examples."
        for expression in examples:
            assert len(expression.split()) == 5
            assert croniter.is_valid(expression)
            assert not re.search(r"[A-Za-z]", expression.split()[4])

    def test_redundant_tasks_playbook_is_not_shipped_as_on_demand_skill(self):
        from framework.skills.defaults import _default_skills_root, load_skill_defaults

        skills = load_skill_defaults(root=_default_skills_root(), strict=True)
        by_name = {skill.name: skill for skill in skills}

        assert "tasks-agent-playbook" not in by_name
        assert sorted(name for name, skill in by_name.items() if "agent-playbook" in skill.tags) == [
            "emails-agent-playbook",
            "meetings-agent-playbook",
            "records-agent-playbook",
            "snowflake-agent-playbook",
        ]
