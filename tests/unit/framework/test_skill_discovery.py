"""Tests for skill default discovery, including customer content roots.

Covers:
- ``load_skill_defaults(root=tmp_path)`` walks a single explicit root.
- ``load_skill_defaults()`` (no args) unions framework + customer roots.
- Name collision between framework and customer keeps the framework version
  and logs a WARN — first-wins semantics matching ``register_default`` for
  artifacts.
- Folder name (not frontmatter) is the canonical skill identifier.
- Numeric ``N-`` prefixes on folder names are stripped.
"""

from __future__ import annotations

from pathlib import Path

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
    original = module.logger.warning

    def spy(msg, *args, **kwargs):
        captured.append(msg)
        return original(msg, *args, **kwargs)

    monkeypatch.setattr(module.logger, "warning", spy)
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

    def test_folder_name_is_nfkc_normalized(self, tmp_path: Path):
        # A filesystem can hand us a decomposed form (``e`` + combining acute)
        # while a user types the precomposed form (``é``). NFKC normalization
        # makes the canonical name stable across those two spellings so
        # ``skill_id_for`` produces the same UUID either way.
        decomposed = "café-skill"  # "café-skill" with combining acute
        _write_skill(tmp_path, decomposed, "NFKC stability.")

        from framework.skills.defaults import load_skill_defaults

        skills = load_skill_defaults(root=tmp_path)
        assert [s.name for s in skills] == ["café-skill"]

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


class TestCustomerRoots:
    def test_default_call_unions_framework_and_customer(self, monkeypatch, tmp_path: Path):
        customer_root = tmp_path / "customer" / "skills"
        _write_skill(customer_root, "customer-unique-skill", "A skill the customer shipped.")

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(skill_defaults_module, "customer_skill_roots", lambda: [customer_root])

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert "customer-unique-skill" in names, "Customer skill should appear in the default (no-arg) load"

    def test_framework_wins_on_name_collision(self, monkeypatch, tmp_path: Path):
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

        customer_root = tmp_path / "customer" / "skills"
        _write_skill(customer_root, "shared-name", "Customer attempt to shadow.", body="Customer body.")

        monkeypatch.setattr(
            skill_defaults_module,
            "_scan_skill_root",
            lambda base: (
                [framework_skill]
                if base == skill_defaults_module._default_skills_root()
                else [
                    SkillDefault(
                        id=skill_id_for("shared-name"),
                        name="shared-name",
                        description="Customer attempt to shadow.",
                        body="Customer body.",
                        default_agents=[],
                        files={},
                    )
                ]
                if base == customer_root
                else []
            ),
        )
        monkeypatch.setattr(skill_defaults_module, "customer_skill_roots", lambda: [customer_root])

        warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
        skills = load_skill_defaults()

        shared = [s for s in skills if s.name == "shared-name"]
        assert len(shared) == 1, "Shadowed skill should not appear twice"
        assert shared[0].body == "Framework body.", "Framework version must win"
        assert any("shadows a framework skill" in m for m in warnings), f"Expected shadow WARN, got: {warnings}"

    def test_multiple_customer_roots_are_unioned(self, monkeypatch, tmp_path: Path):
        root_a = tmp_path / "a" / "skills"
        root_b = tmp_path / "b" / "skills"
        _write_skill(root_a, "skill-from-a", "First customer root.")
        _write_skill(root_b, "skill-from-b", "Second customer root.")

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(
            skill_defaults_module,
            "customer_skill_roots",
            lambda: [root_a, root_b],
        )

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert {"skill-from-a", "skill-from-b"} <= names

    def test_no_customer_roots_matches_framework_only(self, monkeypatch):
        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(skill_defaults_module, "customer_skill_roots", list)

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
def test_invalid_skill_is_skipped_with_warning(
    monkeypatch, tmp_path: Path, folder_name: str, frontmatter: str, body: str
):
    skill_dir = tmp_path / folder_name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")

    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
    skills = load_skill_defaults(root=tmp_path)

    assert skills == []
    assert any("Skipping invalid skill default" in m for m in warnings)
