"""
Shared validation helpers for prompt configuration payloads.
"""

from __future__ import annotations

from typing import Any

from framework.prompts.errors import PromptBlockContractError


def validate_unique_string_list(value: Any, *, list_label: str, item_label: str) -> list[str]:
    """Validate a list of unique, non-blank strings without surrounding whitespace."""
    if not isinstance(value, list):
        raise PromptBlockContractError(f"{list_label} must be a list")
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise PromptBlockContractError(f"{item_label} at index {index} must be a string")
        if not item:
            raise PromptBlockContractError(f"{item_label} at index {index} cannot be blank")
        if item != item.strip():
            raise PromptBlockContractError(
                f"{item_label} at index {index} cannot contain leading or trailing whitespace"
            )
        if item in seen:
            raise PromptBlockContractError(f"duplicate {item_label} {item!r}")
        seen.add(item)
    return list(value)


def validate_prompt_block_ids(value: Any, *, field_name: str = "prompt block IDs") -> list[str]:
    return validate_unique_string_list(value, list_label=field_name, item_label=field_name)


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
