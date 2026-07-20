"""Shared account-field cache readers for account-research tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import json
from typing import Any

from framework.exceptions import ToolError
from tools.research.account_research.sources._utils import is_cache_fresh, parse_cache_timestamp


async def read_cached_account_payload(
    account_id: str,
    *,
    field: str,
    max_age_days: int,
    tool_name: str,
    has_required_payload: Callable[[dict[str, Any]], bool],
    read_field: Callable[..., Awaitable[Any]],
) -> tuple[dict[str, Any], str] | None:
    """Read and freshness-check a cached account-field payload."""
    cached = await read_field(account_id, field, tool_name=tool_name)
    if not cached:
        return None

    try:
        parsed = json.loads(cached)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ToolError(
            f"Cached {field} is not valid JSON.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        ) from exc
    if not isinstance(parsed, dict):
        raise ToolError(
            f"Cached {field} must be a JSON object.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )
    if not has_required_payload(parsed):
        raise ToolError(
            f"Cached {field} has an invalid payload.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )

    timestamp_field = f"{field}_generated_at"
    generated_at = await read_field(account_id, timestamp_field, tool_name=tool_name)
    if not generated_at:
        raise ToolError(
            f"Cached {field} requires companion field {timestamp_field}.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )
    if parse_cache_timestamp(generated_at) is None:
        raise ToolError(
            f"Cached {timestamp_field} is not a valid timestamp.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )
    if not is_cache_fresh(generated_at, max_age_days=max_age_days):
        return None

    return parsed, generated_at
