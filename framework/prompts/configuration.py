"""
Shared normalization helpers for prompt configuration payloads.
"""

from __future__ import annotations

from typing import Any

CUSTOM_INSTRUCTIONS_BLOCK_ID = "custom_instructions"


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


def static_block_ids_with_custom_instructions(
    static_block_ids: Any,
    custom_instructions: Any,
) -> list[str]:
    """Normalize static block IDs and sync the virtual custom-instructions block."""
    block_ids = [
        block_id
        for block_id in normalize_prompt_block_ids(static_block_ids)
        if block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID
    ]
    if normalize_prompt_custom_instructions(custom_instructions) is not None:
        block_ids.append(CUSTOM_INSTRUCTIONS_BLOCK_ID)
    return block_ids
