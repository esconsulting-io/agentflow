"""
Shared validation helpers for prompt configuration payloads.
"""

from __future__ import annotations

from typing import Any

from framework.prompts.errors import PromptBlockContractError

CUSTOM_INSTRUCTIONS_BLOCK_ID = "custom_instructions"


def validate_prompt_block_ids(
    value: Any,
    *,
    field_name: str = "prompt block IDs",
) -> list[str]:
    if not isinstance(value, list):
        raise PromptBlockContractError(f"{field_name} must be a list")

    validated: list[str] = []
    seen: set[str] = set()
    for index, block_id in enumerate(value):
        if not isinstance(block_id, str):
            raise PromptBlockContractError(f"{field_name} at index {index} must be a string")
        if not block_id:
            raise PromptBlockContractError(f"{field_name} at index {index} cannot be blank")
        if block_id != block_id.strip():
            raise PromptBlockContractError(
                f"{field_name} at index {index} cannot contain leading or trailing whitespace"
            )
        if block_id in seen:
            raise PromptBlockContractError(f"duplicate {field_name} value {block_id!r}")
        validated.append(block_id)
        seen.add(block_id)
    return validated


def validate_prompt_custom_instructions(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PromptBlockContractError("custom_instructions must be a string")
    if not value:
        raise PromptBlockContractError("custom_instructions cannot be blank")
    if value != value.strip():
        raise PromptBlockContractError("custom_instructions cannot contain leading or trailing whitespace")
    return value


def static_block_ids_with_custom_instructions(
    static_block_ids: Any,
    custom_instructions: Any,
) -> list[str]:
    """Validate static block IDs and sync the virtual custom-instructions block."""
    block_ids = [
        block_id
        for block_id in validate_prompt_block_ids(static_block_ids, field_name="static_block_ids")
        if block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID
    ]
    if validate_prompt_custom_instructions(custom_instructions) is not None:
        block_ids.append(CUSTOM_INSTRUCTIONS_BLOCK_ID)
    return block_ids
