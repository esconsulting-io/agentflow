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


async def _fetch_timeline(
    *,
    account_id: str | None = None,
    contact_id: str | None = None,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
) -> dict[str, Any]:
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
