"""Pydantic-level validation for the skill / artifact-type create request bodies.

Covers what used to live in `_validate_skill_name` (skills.py) and
`_validate_name` (artifact_types.py), now declared via `Field(pattern=...)`.
"""

from __future__ import annotations

import json

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.artifact_types import ArtifactTypeCreateRequest
from agentflow_core.app.endpoints.skills import SkillCreateRequest, SkillUpdateRequest
from agentflow_core.skills.draft import SkillDraftContent, parse_skill_import
from agentflow_core.skills.validation import (
    MAX_SKILL_BODY_LENGTH,
    MAX_SKILL_FILE_CONTENT_LENGTH,
    MAX_SKILL_TAG_LENGTH,
    MAX_TAGS_PER_SKILL,
)


def test_converted_canvas_requirements_fit_skill_editors_import_and_public_schemas() -> None:
    """A valid old full list plus both converted canvas requirements stays editable/importable;
    schemas advertise the same bound and a 23rd requirement is refused."""
    artifacts = [f"existing_{index}" for index in range(20)] + ["html_canvas", "motion_html_canvas"]
    for model, fields in (
        (SkillDraftContent, {"name": "canvas-upgrade", "description": "Saved skill"}),
        (SkillCreateRequest, {"name": "canvas-upgrade", "description": "Saved skill"}),
        (SkillUpdateRequest, {}),
    ):
        assert model(**fields, required_artifacts=artifacts).required_artifacts == artifacts
        with pytest.raises(ValueError, match="At most 22 required artifacts allowed"):
            model(**fields, required_artifacts=[*artifacts, "one_more"])
        field = model.model_json_schema()["properties"]["required_artifacts"]
        branches = field.get("anyOf", [field])
        assert [branch.get("maxItems") for branch in branches if branch.get("type") == "array"] == [22]
    markdown = "---\nname: canvas-upgrade\ndescription: Saved skill\nrequired_artifacts: "
    files = {"SKILL.md": markdown + json.dumps(artifacts) + "\n---\nAuthored body."}
    assert parse_skill_import(files).required_artifacts == artifacts
    with pytest.raises(ValueError, match="At most 22 required artifacts allowed"):
        parse_skill_import({"SKILL.md": markdown + json.dumps([*artifacts, "one_more"]) + "\n---\nAuthored body."})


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
    body = SkillDraftContent(name=name, description="ok")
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
        SkillDraftContent(name=name, description="ok")


def test_skill_create_rejects_whitespace_only_description() -> None:
    with pytest.raises(ValidationError):
        SkillDraftContent(name="my-skill", description="   ")


def test_skill_create_rejects_padded_description() -> None:
    with pytest.raises(ValidationError):
        SkillDraftContent(name="my-skill", description=" ok ")


def test_skill_update_rejects_whitespace_only_description() -> None:
    with pytest.raises(ValidationError):
        SkillUpdateRequest(description="   ")


def test_skill_update_rejects_padded_description() -> None:
    with pytest.raises(ValidationError):
        SkillUpdateRequest(description="new description ")


def test_skill_body_size_is_bounded() -> None:
    with pytest.raises(ValidationError):
        SkillDraftContent(
            name="my-skill",
            description="ok",
            body="x" * (MAX_SKILL_BODY_LENGTH + 1),
        )


def test_skill_support_file_content_size_is_bounded() -> None:
    with pytest.raises(ValidationError):
        SkillDraftContent(
            name="my-skill",
            description="ok",
            files={"references/huge.md": "x" * (MAX_SKILL_FILE_CONTENT_LENGTH + 1)},
        )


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


# ---- Skill tags (kebab-case, max 10 entries, max 64 chars per tag) ----------


def test_skill_tags_default_to_empty_list() -> None:
    body = SkillDraftContent(name="my-skill", description="ok")
    assert body.tags == []


def test_skill_tags_accept_kebab_case() -> None:
    body = SkillDraftContent(
        name="my-skill",
        description="ok",
        tags=["email", "drafting", "agent-playbook"],
    )
    assert body.tags == ["email", "drafting", "agent-playbook"]


@pytest.mark.parametrize(
    "tag",
    [
        "Email",  # uppercase
        "agent_playbook",  # underscore
        "-leading",  # leading hyphen
        "trailing-",  # trailing hyphen
        "double--hyphen",  # consecutive hyphens
        "has space",  # whitespace inside
        " agent-playbook ",  # surrounding whitespace
        "dot.tag",  # punctuation
    ],
)
def test_skill_tags_reject_invalid_shape(tag: str) -> None:
    with pytest.raises(ValidationError):
        SkillDraftContent(name="my-skill", description="ok", tags=[tag])


def test_skill_tags_reject_too_many() -> None:
    too_many = [f"tag-{i}" for i in range(MAX_TAGS_PER_SKILL + 1)]
    with pytest.raises(ValidationError):
        SkillDraftContent(name="my-skill", description="ok", tags=too_many)


def test_skill_tags_reject_duplicates() -> None:
    with pytest.raises(ValidationError):
        SkillDraftContent(name="my-skill", description="ok", tags=["email", "email"])


def test_skill_tags_reject_too_long() -> None:
    long_tag = "a" * (MAX_SKILL_TAG_LENGTH + 1)
    with pytest.raises(ValidationError):
        SkillDraftContent(name="my-skill", description="ok", tags=[long_tag])


def test_skill_update_tags_none_means_leave_unchanged() -> None:
    body = SkillUpdateRequest(description="new description")
    assert body.tags is None


def test_skill_update_tags_empty_list_means_clear() -> None:
    body = SkillUpdateRequest(tags=[])
    assert body.tags == []


def test_skill_update_tags_validate_same_as_create() -> None:
    with pytest.raises(ValidationError):
        SkillUpdateRequest(tags=["Bad-Case"])


def test_skill_update_delete_files_rejects_duplicate_paths() -> None:
    with pytest.raises(ValidationError):
        SkillUpdateRequest(delete_files=["references/old.md", "references/old.md"])


def test_skill_update_rejects_same_file_upsert_and_delete() -> None:
    with pytest.raises(ValidationError):
        SkillUpdateRequest(files={"references/guide.md": "new"}, delete_files=["references/guide.md"])


def test_skill_update_rejects_noops() -> None:
    for noop in ({"expected_revision": 3}, {"files": {}, "delete_files": []}):
        with pytest.raises(ValidationError, match="At least one skill field change"):
            SkillUpdateRequest(**noop)


def test_skill_files_reject_non_relative_support_paths() -> None:
    for path in ("../secret.md", "references/SKILL.md"):
        with pytest.raises(ValidationError):
            SkillDraftContent(name="custom-skill", description="Custom skill", files={path: "nope"})


def test_skill_required_tools_reject_malformed_lists() -> None:
    for value in (["has space"], ["dup", "dup"], [f"tool_{i}" for i in range(21)]):
        with pytest.raises(ValidationError):
            SkillDraftContent(name="custom-skill", description="Custom skill", required_tools=value)
        with pytest.raises(ValidationError):
            SkillUpdateRequest(required_tools=value)
