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
