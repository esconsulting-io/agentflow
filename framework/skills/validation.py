"""Shared validation rules for skill names, descriptions, and tags."""

from __future__ import annotations

import re

from framework.artifacts.type_names import validate_required_artifact_types

MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_TAG_LENGTH = 64
MAX_TAGS_PER_SKILL = 10
MAX_REQUIRED_TOOLS_PER_SKILL = 20
MAX_REQUIRED_ARTIFACTS_PER_SKILL = 20
MAX_SKILL_BODY_LENGTH = 200_000
MAX_SKILL_FILE_CONTENT_LENGTH = 200_000
MAX_SKILL_FILE_PATH_LENGTH = 500
SKILL_NAME_PATTERN_TEXT = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SKILL_NAME_PATTERN = re.compile(SKILL_NAME_PATTERN_TEXT)


def validate_skill_name(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Skill name must be a non-empty string")
    if value != value.strip():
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
    if value != value.strip():
        raise ValueError("Skill description cannot contain leading or trailing whitespace")
    if len(value) > MAX_DESCRIPTION_LENGTH:
        raise ValueError(f"Skill description exceeds {MAX_DESCRIPTION_LENGTH} chars")
    return value


def validate_skill_file_path(path: object) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError("Skill support file paths must be non-empty strings")
    if len(path) > MAX_SKILL_FILE_PATH_LENGTH:
        raise ValueError(f"Skill support file path '{path}' exceeds {MAX_SKILL_FILE_PATH_LENGTH} chars")
    parts = path.split("/")
    if path.startswith("/") or "\\" in path or "SKILL.md" in parts:
        raise ValueError(f"Skill support file path '{path}' must be a relative POSIX support-file path")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"Skill support file path '{path}' must not contain empty, '.', or '..' segments")
    return path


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


def validate_skill_tags(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ValueError("Field 'tags' must be a list")

    validated: list[str] = []
    seen: set[str] = set()
    for tag in value:
        if not isinstance(tag, str):
            raise ValueError("Field 'tags' must contain only non-empty strings")
        if not tag:
            raise ValueError("Field 'tags' must contain only non-empty strings")
        if tag != tag.strip():
            raise ValueError(f"Tag '{tag}' cannot contain surrounding whitespace")
        if len(tag) > MAX_TAG_LENGTH:
            raise ValueError(f"Tag '{tag}' exceeds {MAX_TAG_LENGTH} chars")
        if not SKILL_NAME_PATTERN.fullmatch(tag):
            raise ValueError(
                f"Tag '{tag}' must be lowercase alphanumeric with single hyphens (matches {SKILL_NAME_PATTERN_TEXT})"
            )
        if tag in seen:
            raise ValueError(f"Duplicate tag '{tag}'")
        validated.append(tag)
        seen.add(tag)
    if len(validated) > MAX_TAGS_PER_SKILL:
        raise ValueError(f"At most {MAX_TAGS_PER_SKILL} tags allowed (got {len(validated)})")
    return validated


def _validate_skill_tool_requirements(value: object, *, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Field '{field_name}' must be a list")

    validated: list[str] = []
    seen: set[str] = set()
    for tool_name in value:
        if not isinstance(tool_name, str) or not tool_name:
            raise ValueError(f"Field '{field_name}' must contain only non-empty strings")
        if tool_name != tool_name.strip():
            raise ValueError(f"Required tool '{tool_name}' cannot contain surrounding whitespace")
        if len(tool_name) > 128:
            raise ValueError(f"Required tool '{tool_name}' exceeds 128 chars")
        if any(char.isspace() for char in tool_name):
            raise ValueError(f"Required tool '{tool_name}' cannot contain whitespace")
        if tool_name in seen:
            raise ValueError(f"Duplicate required tool '{tool_name}'")
        validated.append(tool_name)
        seen.add(tool_name)

    if len(validated) > MAX_REQUIRED_TOOLS_PER_SKILL:
        raise ValueError(f"At most {MAX_REQUIRED_TOOLS_PER_SKILL} required tools allowed")
    return validated


def validate_skill_required_tools(value: object) -> list[str]:
    """Validate exact runtime tool names that must all be available.

    Format-only by design: this checks shape (non-empty, whitespace-free,
    <=128 chars, <=20 entries, no dups) but deliberately does NOT verify the
    names against the tenant's active tools. Tools are per-tenant and skills
    legitimately outlive tool activation (every framework-seeded skill already
    references tools inactive in some tenants). Existence is enforced at the
    boundary that needs it: runtime ``Skill.is_available_for_runtime`` hides the
    skill when a required tool is absent, and attach/convergence
    (``_expand_required_tool_ids_in_session``) raises loudly when an agent must
    actually receive the tool.
    """
    return _validate_skill_tool_requirements(value, field_name="required_tools")


def validate_skill_required_artifacts(value: object) -> list[str]:
    """Validate exact artifact type names a skill teaches, all of which must be available.

    Format-only, like ``validate_skill_required_tools``: artifact types are
    per-tenant rows, so existence is enforced where it matters. Runtime
    ``Skill.is_available_for_runtime`` hides the skill unless every type is
    assigned and runtime-enabled for the run, and attach convergence raises when
    an agent must receive a type the tenant does not have.
    """
    validated = validate_required_artifact_types(value, owner_label="Skill")
    if len(validated) > MAX_REQUIRED_ARTIFACTS_PER_SKILL:
        raise ValueError(f"At most {MAX_REQUIRED_ARTIFACTS_PER_SKILL} required artifacts allowed")
    return validated
