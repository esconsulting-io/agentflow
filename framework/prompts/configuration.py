"""
Shared validation helpers for prompt configuration payloads.
"""

from __future__ import annotations

from typing import Any

from framework.prompts.errors import PromptBlockContractError
from framework.utils.validation import validate_unique_string_list


def validate_prompt_block_ids(value: Any, *, field_name: str = "prompt block IDs") -> list[str]:
    return validate_unique_string_list(
        value, list_label=field_name, item_label=field_name, error=PromptBlockContractError
    )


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
