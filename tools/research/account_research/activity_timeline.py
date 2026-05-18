"""
Activity timeline tools for fetching interleaved email + meeting activity.

Provides ``get_account_activity_timeline``, ``get_contact_activity_timeline``,
and ``get_opportunity_activity_timeline`` that reuse the same data-fetching
logic as the ``/api/activity/timeline`` REST endpoint.
"""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_bearer_token
from framework.exceptions import ToolError
from framework.services.activity_timeline_service import ActivityTimelineError, fetch_activity_timeline
from framework.services.graphql_client import get_graphql_client

_ALLOWED_ACTIVITY_TYPES = {"email", "meeting"}
_DEFAULT_DAYS = 60
_DEFAULT_LIMIT = 20


async def _fetch_timeline(
    *,
    account_id: str | None = None,
    contact_id: str | None = None,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
) -> dict[str, Any]:
    types, days, limit = _normalize_timeline_inputs(types=types, days=days, limit=limit)
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="activity_timeline")
    bearer_token = get_bearer_token()

    try:
        result = await fetch_activity_timeline(
            client=client,
            bearer_token=bearer_token,
            account_id=account_id,
            contact_id=contact_id,
            types=types,
            days=days,
            limit=limit,
        )
    except ActivityTimelineError as exc:
        raise ToolError(exc.detail, tool_name="activity_timeline") from exc
    except Exception as exc:
        raise ToolError(
            f"Failed to load activity timeline data: {exc}",
            tool_name="activity_timeline",
        ) from exc

    return result.model_dump(mode="json", exclude_none=True)


def _normalize_timeline_inputs(
    *,
    types: list[str] | None,
    days: int,
    limit: int,
) -> tuple[list[str] | None, int, int]:
    return (
        _normalize_activity_types(types),
        _clamp_int(days, default=_DEFAULT_DAYS, minimum=1, maximum=365, field_name="days"),
        _clamp_int(limit, default=_DEFAULT_LIMIT, minimum=1, maximum=100, field_name="limit"),
    )


def _normalize_activity_types(types: list[str] | None) -> list[str] | None:
    if types is None:
        return None
    if isinstance(types, str) or not isinstance(types, list | tuple | set):
        raise ToolError(
            "Activity timeline types must be a list containing only 'email' and/or 'meeting'.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )

    normalized: list[str] = []
    invalid: list[str] = []
    for raw_type in types:
        activity_type = str(raw_type or "").strip().lower()
        if not activity_type:
            continue
        if activity_type not in _ALLOWED_ACTIVITY_TYPES:
            invalid.append(activity_type)
            continue
        if activity_type not in normalized:
            normalized.append(activity_type)

    if invalid:
        allowed = ", ".join(sorted(_ALLOWED_ACTIVITY_TYPES))
        raise ToolError(
            f"Unsupported activity timeline type(s): {', '.join(invalid)}. Allowed types: {allowed}.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    return normalized or None


def _clamp_int(value: Any, *, default: int, minimum: int, maximum: int, field_name: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ToolError(
            f"Activity timeline {field_name} must be an integer.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(
            f"Activity timeline {field_name} must be an integer.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        ) from exc
    return max(minimum, min(maximum, parsed))


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Activity Timeline",
    tags=["account", "activity", "timeline", "artifact"],
    group="Account Intelligence",
    icon="calendar",
)
async def get_account_activity_timeline(
    account_id: str,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Fetch interleaved email + meeting activity for an account.

    Emit the result as an ``<account_activity_timeline ref="CACHE_ID" />``
    artifact tag.

    Args:
        account_id: The Syncly account ID.
        types: Activity types to include (default: ["email", "meeting"]).
        days: Look-back window in days (default: 60).
        limit: Maximum items to return (default: 20).
    """
    return await _fetch_timeline(
        account_id=account_id,
        types=types,
        days=days,
        limit=limit,
    )


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Contact Activity Timeline",
    tags=["contact", "activity", "timeline", "artifact"],
    group="Account Intelligence",
    icon="calendar",
)
async def get_contact_activity_timeline(
    contact_id: str,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Fetch interleaved email + meeting activity for a specific contact.

    Emit the result as an ``<contact_activity_timeline ref="CACHE_ID" />``
    artifact tag.

    Args:
        contact_id: The Syncly contact ID.
        types: Activity types to include (default: ["email", "meeting"]).
        days: Look-back window in days (default: 60).
        limit: Maximum items to return (default: 20).
    """
    return await _fetch_timeline(
        contact_id=contact_id,
        types=types,
        days=days,
        limit=limit,
    )


async def _resolve_opportunity_account_id(opportunity_id: str) -> str:
    """Look up the parent account id for a Syncly opportunity."""
    from tools.records.records_tools import GET_OPPORTUNITY_QUERY

    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="activity_timeline")
    bearer_token = get_bearer_token()

    result = await client.execute(
        "GetSynclyOpportunity",
        GET_OPPORTUNITY_QUERY,
        variables={"opportunityId": opportunity_id},
        profile="default",
        bearer_token_override=bearer_token,
    )
    record = result.get("synclyOpportunity") if isinstance(result, dict) else None
    if record is None and isinstance(result, dict) and isinstance(result.get("data"), dict):
        record = result["data"].get("synclyOpportunity")
    if not isinstance(record, dict):
        raise ToolError(
            f"Opportunity '{opportunity_id}' not found",
            tool_name="activity_timeline",
        )
    account_id = str(record.get("accountId") or "").strip()
    if not account_id:
        raise ToolError(
            f"Opportunity '{opportunity_id}' has no parent account",
            tool_name="activity_timeline",
        )
    return account_id


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Opportunity Activity Timeline",
    tags=["opportunity", "activity", "timeline", "artifact"],
    group="Account Intelligence",
    icon="calendar",
)
async def get_opportunity_activity_timeline(
    opportunity_id: str,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
) -> dict[str, Any]:
    """
    Fetch interleaved email + meeting activity scoped to an opportunity's
    parent account.

    Emit the result as an ``<opportunity_activity_timeline ref="CACHE_ID" />``
    artifact tag.

    Args:
        opportunity_id: The Syncly opportunity ID.
        types: Activity types to include (default: ["email", "meeting"]).
        days: Look-back window in days (default: 60).
        limit: Maximum items to return (default: 20).
    """
    account_id = await _resolve_opportunity_account_id(opportunity_id)
    result = await _fetch_timeline(
        account_id=account_id,
        types=types,
        days=days,
        limit=limit,
    )
    # Rescope the returned shape so callers can tell this was opportunity-scoped.
    result["scope"] = "opportunity"
    result["scope_id"] = opportunity_id
    result["account_id"] = account_id
    return result
