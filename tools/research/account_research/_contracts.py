"""Shared account-research tool contracts."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework.exceptions import ToolError

MAX_ACCOUNT_ID_CHARS = 128
ACCOUNT_ID_PATTERN = r"^\S+$"

AccountId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_ACCOUNT_ID_CHARS, pattern=ACCOUNT_ID_PATTERN),
]


def require_account_id(value: Any, *, tool_name: str) -> str:
    """Validate the exact account id contract without trimming or coercion."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_ACCOUNT_ID_CHARS
        or any(char.isspace() for char in value)
    ):
        raise ToolError(
            "account_id must be a non-empty account ID without whitespace "
            f"and no longer than {MAX_ACCOUNT_ID_CHARS} characters.",
            tool_name=tool_name,
            error_type="INVALID_ARGUMENT",
        )
    return value
