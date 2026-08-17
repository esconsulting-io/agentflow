"""Shared validation helpers for goal tools."""

from __future__ import annotations

from typing import Any

from framework.exceptions import ToolError


def _tool_error(tool_name: str, message: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


def _runtime_id(value: Any, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} is required")
    return value
