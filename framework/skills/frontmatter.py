"""Portable skill metadata, preserved separately from runtime instructions."""

from __future__ import annotations

import json

from pydantic import JsonValue, StrictStr, TypeAdapter

SKILL_CONTENT_FIELDS = frozenset({"name", "description", "tags", "required_tools", "required_artifacts"})
DESCRIPTIVE_FRONTMATTER_FIELDS = frozenset({"license", "compatibility", "metadata"})
MAX_FRONTMATTER_LENGTH = 200_000
_FRONTMATTER_ADAPTER = TypeAdapter(dict[StrictStr, JsonValue])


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
        if name == "compatibility" and len(field) > 500:
            raise ValueError("Field 'compatibility' must not exceed 500 characters")
    if "metadata" in frontmatter:
        metadata = frontmatter["metadata"]
        if not isinstance(metadata, dict) or any(not isinstance(item, str) for item in metadata.values()):
            raise ValueError("Field 'metadata' must be a mapping of string keys to string values")
    try:
        serialized = json.dumps(frontmatter, allow_nan=False)
    except ValueError as exc:
        raise ValueError("Skill frontmatter must contain only finite JSON values") from exc
    if len(serialized) > MAX_FRONTMATTER_LENGTH:
        raise ValueError(f"Skill frontmatter must not exceed {MAX_FRONTMATTER_LENGTH} characters")
    return frontmatter


def ignored_skill_frontmatter_fields(frontmatter: dict[str, JsonValue]) -> list[str]:
    return sorted(set(frontmatter) - DESCRIPTIVE_FRONTMATTER_FIELDS)
