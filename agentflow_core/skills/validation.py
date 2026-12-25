"""Validation rules for skill content, and the annotated field types built from them.

Every limit is a named constant here; other layers import it rather than
restating the number. Plain validators check type and contract, raise
``ValueError``, and never coerce. The ``Skill*`` annotated types reuse them in
Pydantic models.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field, JsonValue, StrictStr, TypeAdapter

from agentflow_core.artifacts.type_names import validate_required_artifact_types
from agentflow_core.utils.validation import is_unpadded_str

MAX_SKILL_NAME_LENGTH = 64
MAX_SKILL_DESCRIPTION_LENGTH = 1024
MAX_SKILL_TAG_LENGTH = 64
MAX_TAGS_PER_SKILL = 10
MAX_SKILL_REQUIRED_TOOL_NAME_LENGTH = 128
MAX_REQUIRED_TOOLS_PER_SKILL = 20
# Preserve a previously valid full list when both retired canvas tool requirements become artifacts.
MAX_REQUIRED_ARTIFACTS_PER_SKILL = 22
MAX_REQUIRED_SKILLS_PER_SKILL = 20
MAX_SKILL_BODY_LENGTH = 200_000
MAX_SKILL_FILE_CONTENT_LENGTH = 200_000
MAX_SKILL_FILE_PATH_LENGTH = 500
MAX_SKILL_FRONTMATTER_LENGTH = 200_000
MAX_SKILL_COMPATIBILITY_LENGTH = 500
SKILL_NAME_PATTERN_TEXT = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SKILL_NAME_PATTERN = re.compile(SKILL_NAME_PATTERN_TEXT)

# Frontmatter keys with a dedicated skill field; descriptive frontmatter may not reuse them.
SKILL_CONTENT_FIELDS = frozenset(
    {"name", "description", "tags", "required_tools", "required_artifacts", "required_skills"}
)
_FRONTMATTER_ADAPTER = TypeAdapter(dict[StrictStr, JsonValue])


def validate_skill_name(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Skill name must be a non-empty string")
    if not is_unpadded_str(value):
        raise ValueError("Skill name cannot contain leading or trailing whitespace")
    if len(value) > MAX_SKILL_NAME_LENGTH:
        raise ValueError(f"Skill name exceeds {MAX_SKILL_NAME_LENGTH} chars")
    if not SKILL_NAME_PATTERN.fullmatch(value):
        raise ValueError(
            f"Skill name must be lowercase alphanumeric with single hyphens (matches {SKILL_NAME_PATTERN_TEXT})"
        )
    return value


def validate_skill_description(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Skill description must be a non-empty string")
    if not is_unpadded_str(value):
        raise ValueError("Skill description cannot contain leading or trailing whitespace")
    if len(value) > MAX_SKILL_DESCRIPTION_LENGTH:
        raise ValueError(f"Skill description exceeds {MAX_SKILL_DESCRIPTION_LENGTH} chars")
    return value


def _validate_relative_path(path: object, *, label: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError(f"{label}s must be non-empty strings")
    if len(path) > MAX_SKILL_FILE_PATH_LENGTH:
        raise ValueError(f"{label} '{path}' exceeds {MAX_SKILL_FILE_PATH_LENGTH} chars")
    if path.startswith("/") or "\\" in path:
        raise ValueError(f"{label} '{path}' must be a relative POSIX path")
    if any(part in {"", ".", ".."} for part in path.split("/")):
        raise ValueError(f"{label} '{path}' must not contain empty, '.', or '..' segments")
    return path


def validate_skill_upload_path(path: object) -> str:
    """Validate one uploaded file path; an upload may include its ``SKILL.md``."""
    return _validate_relative_path(path, label="Skill upload path")


def validate_skill_file_path(path: object) -> str:
    """Validate one support-file path; the ``SKILL.md`` body lives on the skill row, never in support files."""
    validated = _validate_relative_path(path, label="Skill support file path")
    if "SKILL.md" in validated.split("/"):
        raise ValueError(
            f"Skill support file path '{validated}' names SKILL.md, which is the skill body, not a support file"
        )
    return validated


def validate_skill_files(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("Skill files must map string paths to string contents")
    validated: dict[str, str] = {}
    for path, content in value.items():
        validated_path = validate_skill_file_path(path)
        if not isinstance(content, str):
            raise ValueError("Skill files must map string paths to string contents")
        if len(content) > MAX_SKILL_FILE_CONTENT_LENGTH:
            raise ValueError(f"Skill support file '{path}' exceeds {MAX_SKILL_FILE_CONTENT_LENGTH} chars")
        validated[validated_path] = content
    return validated


def _validate_unique_names(
    value: object,
    *,
    field_name: str,
    item_label: str,
    items_label: str,
    max_count: int | None,
    validate_item: Callable[[str], str],
) -> list[str]:
    """Validate a list of distinct non-empty strings, each checked by ``validate_item``."""
    if not isinstance(value, list):
        raise ValueError(f"Field '{field_name}' must be a list")
    validated: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError(f"Field '{field_name}' must contain only non-empty strings")
        validate_item(item)
        if item in seen:
            raise ValueError(f"Duplicate {item_label} '{item}'")
        validated.append(item)
        seen.add(item)
    if max_count is not None and len(validated) > max_count:
        raise ValueError(f"At most {max_count} {items_label} allowed (got {len(validated)})")
    return validated


def _validate_tag(item: str) -> str:
    if not is_unpadded_str(item):
        raise ValueError(f"Tag '{item}' cannot contain surrounding whitespace")
    if len(item) > MAX_SKILL_TAG_LENGTH:
        raise ValueError(f"Tag '{item}' exceeds {MAX_SKILL_TAG_LENGTH} chars")
    if not SKILL_NAME_PATTERN.fullmatch(item):
        raise ValueError(
            f"Tag '{item}' must be lowercase alphanumeric with single hyphens (matches {SKILL_NAME_PATTERN_TEXT})"
        )
    return item


def _validate_required_tool_name(item: str) -> str:
    if len(item) > MAX_SKILL_REQUIRED_TOOL_NAME_LENGTH:
        raise ValueError(f"Required tool '{item}' exceeds {MAX_SKILL_REQUIRED_TOOL_NAME_LENGTH} chars")
    if any(char.isspace() for char in item):
        raise ValueError(f"Required tool '{item}' cannot contain whitespace")
    return item


def validate_skill_tags(value: object) -> list[str]:
    return _validate_unique_names(
        value,
        field_name="tags",
        item_label="tag",
        items_label="tags",
        max_count=MAX_TAGS_PER_SKILL,
        validate_item=_validate_tag,
    )


def validate_skill_required_tools(value: object) -> list[str]:
    """Validate exact runtime tool names that must all be available.

    Format-only by design: this checks shape (non-empty, whitespace-free,
    at most ``MAX_SKILL_REQUIRED_TOOL_NAME_LENGTH`` chars and
    ``MAX_REQUIRED_TOOLS_PER_SKILL`` entries, no duplicates) but deliberately
    does NOT verify the names against the tenant's active tools. Tools are
    per-tenant and skills legitimately outlive tool activation (every
    framework-seeded skill already references tools inactive in some tenants).
    Existence is enforced at the boundary that needs it: runtime
    ``Skill.is_available_for_runtime`` hides the skill when a required tool is
    absent, and dependency convergence (``sync_agent_tool_requirements``) raises
    loudly when an agent must actually receive the tool.
    """
    return _validate_unique_names(
        value,
        field_name="required_tools",
        item_label="required tool",
        items_label="required tools",
        max_count=MAX_REQUIRED_TOOLS_PER_SKILL,
        validate_item=_validate_required_tool_name,
    )


def validate_skill_required_artifacts(value: object) -> list[str]:
    """Validate exact artifact type names a skill teaches; the dependency graph includes them with the skill.

    Format-only, like ``validate_skill_required_tools``: artifact types are
    per-tenant rows, so existence is enforced where it matters. The runtime
    resource graph omits the skill for a run in which one of its artifact types
    is missing, unavailable or excluded by the caller's runtime policy.
    """
    if not isinstance(value, list):
        raise ValueError("Field 'required_artifacts' must be a list")
    validated = validate_required_artifact_types(value, owner_label="Skill")
    if len(validated) > MAX_REQUIRED_ARTIFACTS_PER_SKILL:
        raise ValueError(f"At most {MAX_REQUIRED_ARTIFACTS_PER_SKILL} required artifacts allowed")
    return validated


def validate_required_skill_names(value: object, *, max_count: int | None) -> list[str]:
    """Validate distinct exact skill names a resource requires (format only, like the other requirement lists).

    Skills are per-tenant rows, so existence is enforced where it matters: the
    runtime resource graph omits a resource whose required skill is missing,
    unavailable or excluded by the caller's runtime policy.
    """
    return _validate_unique_names(
        value,
        field_name="required_skills",
        item_label="required skill",
        items_label="required skills",
        max_count=max_count,
        validate_item=validate_skill_name,
    )


def validate_skill_required_skills(value: object) -> list[str]:
    """Validate the skills a skill requires; the dependency graph includes them with the skill."""
    return validate_required_skill_names(value, max_count=MAX_REQUIRED_SKILLS_PER_SKILL)


def validate_skill_not_self_required(name: str, required_skills: list[str]) -> None:
    """Reject a skill that lists itself in ``required_skills``."""
    if name in required_skills:
        raise ValueError(f"Skill '{name}' cannot require itself")


def validate_skill_delete_file_paths(value: object) -> list[str]:
    """Validate a list of distinct support-file paths to delete."""
    return _validate_unique_names(
        value,
        field_name="delete_files",
        item_label="delete_files path",
        items_label="delete_files paths",
        max_count=None,
        validate_item=validate_skill_file_path,
    )


def validate_skill_frontmatter(value: object) -> dict[str, JsonValue]:
    """Validate descriptive standard fields and preserve other JSON values.

    Other fields (including experimental allowed-tools) are data only. They
    never change permissions, tool requirements, or skill execution.
    """
    frontmatter = _FRONTMATTER_ADAPTER.validate_python(value, strict=True)
    conflicts = sorted(SKILL_CONTENT_FIELDS.intersection(frontmatter))
    if conflicts:
        raise ValueError(f"Use the skill's dedicated fields for: {', '.join(conflicts)}")
    for name in ("license", "compatibility"):
        if name not in frontmatter:
            continue
        field = frontmatter[name]
        if not isinstance(field, str) or not field:
            raise ValueError(f"Field '{name}' must be a non-empty string")
        if name == "compatibility" and len(field) > MAX_SKILL_COMPATIBILITY_LENGTH:
            raise ValueError(f"Field 'compatibility' must not exceed {MAX_SKILL_COMPATIBILITY_LENGTH} characters")
    if "metadata" in frontmatter:
        metadata = frontmatter["metadata"]
        if not isinstance(metadata, dict) or any(not isinstance(item, str) for item in metadata.values()):
            raise ValueError("Field 'metadata' must be a mapping of string keys to string values")
    try:
        serialized = json.dumps(frontmatter, allow_nan=False)
    except ValueError as exc:
        raise ValueError("Skill frontmatter must contain only finite JSON values") from exc
    if len(serialized) > MAX_SKILL_FRONTMATTER_LENGTH:
        raise ValueError(f"Skill frontmatter must not exceed {MAX_SKILL_FRONTMATTER_LENGTH} characters")
    return frontmatter


# The validators are the one enforcer (and own the error messages); ``Field(json_schema_extra=...)`` only
# publishes the same limits in the OpenAPI schema, from the same constants.
SkillName = Annotated[
    str,
    AfterValidator(validate_skill_name),
    Field(json_schema_extra={"minLength": 1, "maxLength": MAX_SKILL_NAME_LENGTH, "pattern": SKILL_NAME_PATTERN_TEXT}),
]
SkillDescription = Annotated[
    str,
    AfterValidator(validate_skill_description),
    Field(json_schema_extra={"minLength": 1, "maxLength": MAX_SKILL_DESCRIPTION_LENGTH}),
]
SkillTags = Annotated[list[str], AfterValidator(validate_skill_tags)]
SkillRequiredTools = Annotated[list[str], AfterValidator(validate_skill_required_tools)]
SkillRequiredArtifacts = Annotated[
    list[str],
    AfterValidator(validate_skill_required_artifacts),
    Field(json_schema_extra={"maxItems": MAX_REQUIRED_ARTIFACTS_PER_SKILL}),
]
SkillRequiredSkills = Annotated[list[str], AfterValidator(validate_skill_required_skills)]
SkillUploadPath = Annotated[str, AfterValidator(validate_skill_upload_path)]
SkillFiles = Annotated[dict[str, StrictStr], AfterValidator(validate_skill_files)]
SkillDeleteFilePaths = Annotated[list[StrictStr], AfterValidator(validate_skill_delete_file_paths)]
SkillFrontmatter = Annotated[dict[str, JsonValue], BeforeValidator(validate_skill_frontmatter)]
