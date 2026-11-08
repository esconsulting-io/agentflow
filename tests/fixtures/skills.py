"""Builders for ``Skill`` and ``SkillDefault`` in tests; every field the models require is set explicitly here."""

from __future__ import annotations

from typing import Any

from framework.skills import Skill
from framework.skills.defaults import SkillDefault


def build_skill(*, id: str, name: str, **overrides: Any) -> Skill:
    """Return a tenant-created, enabled skill with no requirements, overriding any field by keyword."""
    fields: dict[str, Any] = {
        "description": f"{name} description",
        "body": "",
        "tags": (),
        "required_tools": frozenset(),
        "required_artifacts": frozenset(),
        "required_skills": frozenset(),
        "is_available_in_catalog": True,
        "is_registered_to_agent": None,
        "created_by_user_id": None,
        "is_system_skill": False,
        "created_at": None,
        "updated_at": None,
        "revision": 1,
        "frontmatter": {},
        "owner_scope": None,
    }
    fields.update(overrides)
    return Skill(id=id, name=name, **fields)


def build_skill_default(*, id: str, name: str, description: str, body: str, **overrides: Any) -> SkillDefault:
    """Return a plain bundled skill (no agents, requirements, files or env gate), overriding any field by keyword."""
    fields: dict[str, Any] = {
        "default_agents": (),
        "tags": (),
        "required_tools": (),
        "required_artifacts": (),
        "required_skills": (),
        "enabled_env": None,
        "files": {},
        "frontmatter": {},
        "is_templated": False,
    }
    fields.update(overrides)
    return SkillDefault(id=id, name=name, description=description, body=body, **fields)
