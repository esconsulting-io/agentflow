"""Tests for skill default discovery, including customer content roots.

Covers:
- ``load_skill_defaults(root=tmp_path)`` walks a single explicit root.
- ``load_skill_defaults()`` (no args) unions framework + customer roots.
- Name collision between framework and customer keeps the framework version
  and logs a WARN — first-wins semantics matching ``register_default`` for
  artifacts.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def _write_skill(dir_path: Path, name: str, description: str, body: str = "Body text.") -> None:
    """Create a minimal valid SKILL.md fixture under ``dir_path/<name>/``."""
    skill_dir = dir_path / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{body}\n",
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
        # Wire a single customer root that adds a never-before-seen skill.
        # The framework roots load unchanged — we just verify the customer
        # skill appears alongside them.
        customer_root = tmp_path / "customer" / "skills"
        _write_skill(customer_root, "customer-unique-skill", "A skill the customer shipped.")

        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(skill_defaults_module, "customer_skill_roots", lambda: [customer_root])

        skills = load_skill_defaults()
        names = {s.name for s in skills}
        assert "customer-unique-skill" in names, "Customer skill should appear in the default (no-arg) load"

    def test_framework_wins_on_name_collision(self, monkeypatch, tmp_path: Path):
        # Fake a framework skill by making the framework scan return a known name,
        # then have the customer root attempt to shadow it. The customer version
        # must be dropped with a WARN.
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
        # With an empty customer list, the default call returns the same set
        # as a direct framework-root scan. Guards against a regression where
        # the customer-union path accidentally filters the framework set.
        from framework.skills import defaults as skill_defaults_module
        from framework.skills.defaults import load_skill_defaults

        monkeypatch.setattr(skill_defaults_module, "customer_skill_roots", list)

        framework_only = load_skill_defaults(root=skill_defaults_module._default_skills_root())
        default_call = load_skill_defaults()

        assert {s.name for s in framework_only} == {s.name for s in default_call}


@pytest.mark.parametrize(
    "bad_yaml",
    [
        "---\nname: Bad-Case\ndescription: Uppercase name.\n---\nBody",  # uppercase rejected
        "---\nname: ok\n---\nMissing description.",  # missing description
        "---\ndescription: No name.\n---\nBody",  # missing name
    ],
)
def test_invalid_skill_is_skipped_with_warning(monkeypatch, tmp_path: Path, bad_yaml: str):
    skill_dir = tmp_path / "broken-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(bad_yaml, encoding="utf-8")

    from framework.skills import defaults as skill_defaults_module
    from framework.skills.defaults import load_skill_defaults

    warnings = _spy_on_warnings(monkeypatch, skill_defaults_module)
    skills = load_skill_defaults(root=tmp_path)

    assert skills == []
    assert any("Skipping invalid skill default" in m for m in warnings)
