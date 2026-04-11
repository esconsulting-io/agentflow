"""
Shared normalization helpers for prompt configuration payloads.
"""

from __future__ import annotations

from typing import Any


def normalize_prompt_block_ids(
    value: Any,
    *,
    allowed_block_ids: set[str] | None = None,
) -> list[str]:
    if not isinstance(value, list):
        return []

    normalized: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        block_id = item.strip()
        if not block_id or block_id in seen:
            continue
        if allowed_block_ids is not None and block_id not in allowed_block_ids:
            continue
        normalized.append(block_id)
        seen.add(block_id)
    return normalized


def normalize_prompt_custom_instructions(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None
