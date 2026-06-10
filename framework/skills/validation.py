"""Shared validation rules for skill names, descriptions, and tags."""

from __future__ import annotations

import re

MAX_SKILL_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_TAG_LENGTH = 64
MAX_TAGS_PER_SKILL = 10
SKILL_NAME_PATTERN_TEXT = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SKILL_NAME_PATTERN = re.compile(SKILL_NAME_PATTERN_TEXT)


def normalize_skill_tags(value: list[str] | None, *, allow_none: bool = False) -> list[str] | None:
    if value is None:
        if allow_none:
            return None
        return []

    cleaned: list[str] = []
    for tag in value:
        if not isinstance(tag, str):
            raise ValueError("tags must be strings")
        stripped = tag.strip()
        if not stripped:
            continue
        if len(stripped) > MAX_TAG_LENGTH:
            raise ValueError(f"Tag '{stripped}' exceeds {MAX_TAG_LENGTH} chars")
        if not SKILL_NAME_PATTERN.match(stripped):
            raise ValueError(
                f"Tag '{stripped}' must be lowercase alphanumeric with single hyphens "
                f"(matches {SKILL_NAME_PATTERN_TEXT})"
            )
        if stripped not in cleaned:
            cleaned.append(stripped)
    if len(cleaned) > MAX_TAGS_PER_SKILL:
        raise ValueError(f"At most {MAX_TAGS_PER_SKILL} tags allowed (got {len(cleaned)})")
    return cleaned
