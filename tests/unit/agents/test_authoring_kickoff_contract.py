"""The Settings authoring prompts ask a question only when the request is underspecified."""

from __future__ import annotations

import pytest

from agents.artifact_author_agent import ARTIFACT_AUTHOR_ROLE
from framework.skills.defaults import load_skill_defaults

_AUTHORING_SKILLS = ("artifact-authoring", "skill-authoring", "tool-authoring")

# The kickoff message from Settings > Artifacts always carries a name and a description, so a
# rule keyed on that shape fires even when the description already specifies the artifact.
_UNCONDITIONAL_TRIGGERS = (
    "contains only a name and description",
    "supplies a name and description",
)


@pytest.fixture(scope="module")
def authoring_skill_bodies() -> dict[str, str]:
    bodies = {default.name: default.body for default in load_skill_defaults()}
    return {name: bodies[name] for name in _AUTHORING_SKILLS}


def test_artifact_author_role_gates_the_question_on_missing_fields() -> None:
    assert "does not say which fields the artifact should render" in ARTIFACT_AUTHOR_ROLE
    assert "draft immediately" in ARTIFACT_AUTHOR_ROLE
    for trigger in _UNCONDITIONAL_TRIGGERS:
        assert trigger not in ARTIFACT_AUTHOR_ROLE


def test_authoring_skills_gate_the_question_on_missing_requirements(authoring_skill_bodies: dict[str, str]) -> None:
    for name, body in authoring_skill_bodies.items():
        assert "draft immediately" in body, name
        for trigger in _UNCONDITIONAL_TRIGGERS:
            assert trigger not in body, name

    assert "does not say which fields the artifact should render" in authoring_skill_bodies["artifact-authoring"]
    assert (
        "intended trigger, representative requests, or important constraints"
        in (authoring_skill_bodies["skill-authoring"])
    )
    assert "behavior, inputs, output, and side effects" in authoring_skill_bodies["tool-authoring"]
