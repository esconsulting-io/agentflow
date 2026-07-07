"""Shared account-field cache readers for account-research tools."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from tools.research.account_research.sources._utils import is_cache_fresh

logger = get_logger()

_FIELD_IO_ERRORS = (ToolError, RuntimeError, ValueError, KeyError, TypeError, ConnectionError, TimeoutError)


async def read_cached_account_payload(
    account_id: str,
    *,
    field: str,
    max_age_days: int,
    tool_name: str,
    parse_payload: Callable[[str], Any],
    has_required_payload: Callable[[dict[str, Any]], bool],
    read_field: Callable[..., Awaitable[Any]],
) -> tuple[dict[str, Any], str | None] | None:
    """Read and freshness-check a cached account-field payload."""
    try:
        cached = await read_field(account_id, field, tool_name=tool_name)
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to read cached {field} for {account_id}: {e}")
        return None
    if not cached:
        return None

    parsed = parse_payload(cached)
    if not isinstance(parsed, dict):
        return None
    if not has_required_payload(parsed):
        return None

    timestamp_field = f"{field}_generated_at"
    try:
        generated_at = await read_field(account_id, timestamp_field, tool_name=tool_name)
    except _FIELD_IO_ERRORS as e:
        logger.warning(f"Failed to read cached {field} timestamp for {account_id}: {e}")
        return None
    generated_at = generated_at or parsed.get("generated_at")
    if not is_cache_fresh(generated_at, max_age_days=max_age_days):
        return None

    return parsed, generated_at
