"""Shared validation rules for skill names, descriptions, and tags."""

from __future__ import annotations

import re

MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_TAG_LENGTH = 64
MAX_TAGS_PER_SKILL = 10
SKILL_NAME_PATTERN_TEXT = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SKILL_NAME_PATTERN = re.compile(SKILL_NAME_PATTERN_TEXT)


def validate_skill_tags(value: object, *, allow_none: bool = False) -> list[str] | None:
    if value is None:
        if allow_none:
            return None
        return []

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
        if not SKILL_NAME_PATTERN.match(tag):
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
