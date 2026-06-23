"""Helpers for inspecting structured GraphQL errors carried by ToolError."""

from __future__ import annotations

from typing import Any

from framework.exceptions import ToolError


def _error_items_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        return _error_items_from_payload(payload.get("errors"))
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def graphql_error_items(error: ToolError) -> list[dict[str, Any]]:
    details = error.details if isinstance(error.details, dict) else {}
    items: list[dict[str, Any]] = []
    items.extend(_error_items_from_payload(details.get("response")))
    items.extend(_error_items_from_payload(details.get("errors")))
    return items


def has_graphql_error_code(error: ToolError, code: str) -> bool:
    expected = code.strip().upper()
    if not expected:
        return False

    for item in graphql_error_items(error):
        extensions = item.get("extensions")
        actual = extensions.get("code") if isinstance(extensions, dict) else None
        if isinstance(actual, str) and actual.upper() == expected:
            return True
    return False
