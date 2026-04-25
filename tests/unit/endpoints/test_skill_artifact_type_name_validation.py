"""Pydantic-level validation for the skill / artifact-type create request bodies.

Covers what used to live in `_validate_skill_name` (skills.py) and
`_validate_name` (artifact_types.py), now declared via `Field(pattern=...)`.
"""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.artifact_types import ArtifactTypeCreateRequest
from app.endpoints.skills import SkillCreateRequest

pytestmark = [pytest.mark.unit]


# ---- Skill name (kebab-case: ^[a-z0-9]+(-[a-z0-9]+)*$) -----------------------


@pytest.mark.parametrize(
    "name",
    [
        "skill",
        "my-skill",
        "skill-1",
        "a1-b2-c3",
        "x",
    ],
)
def test_skill_name_accepts_kebab_case(name: str) -> None:
    body = SkillCreateRequest(name=name, description="ok")
    assert body.name == name


@pytest.mark.parametrize(
    "name",
    [
        "My-Skill",  # uppercase
        "my_skill",  # underscore
        "-leading",  # leading hyphen
        "trailing-",  # trailing hyphen
        "double--hyphen",  # consecutive hyphens
        "has space",  # whitespace
        "has.dot",  # punctuation
        "",  # blank (also caught by min_length)
    ],
)
def test_skill_name_rejects_invalid(name: str) -> None:
    with pytest.raises(ValidationError):
        SkillCreateRequest(name=name, description="ok")


# ---- Artifact type name (snake-case: ^[a-z0-9_]+$) ---------------------------


@pytest.mark.parametrize(
    "name",
    [
        "thing",
        "my_thing",
        "thing_1",
        "a_1_b_2",
        "x",
    ],
)
def test_artifact_type_name_accepts_snake_case(name: str) -> None:
    body = ArtifactTypeCreateRequest(name=name, description="ok", label="Thing")
    assert body.name == name


@pytest.mark.parametrize(
    "name",
    [
        "My_Thing",  # uppercase
        "my-thing",  # hyphen (kebab, not snake)
        "has space",  # whitespace
        "has.dot",  # punctuation
        "",  # blank (also caught by min_length)
    ],
)
def test_artifact_type_name_rejects_invalid(name: str) -> None:
    with pytest.raises(ValidationError):
        ArtifactTypeCreateRequest(name=name, description="ok", label="Thing")
