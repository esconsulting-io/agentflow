"""Shared validation helpers for record tools."""

from __future__ import annotations

from typing import Any

from framework.exceptions import ToolError


def require_non_empty_string(value: Any, *, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str):
        raise ToolError(f"{field_name} must be a string", tool_name=tool_name)
    trimmed = value.strip()
    if not trimmed:
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    return trimmed


def require_unpadded_string(value: Any, *, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    stripped = value.strip()
    if value != stripped:
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    return value
