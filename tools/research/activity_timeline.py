"""
Activity timeline tools for fetching interleaved email + meeting activity.

Provides ``get_account_activity_timeline``, ``get_contact_activity_timeline``,
and ``get_opportunity_activity_timeline`` that reuse the same data-fetching
logic as the ``/api/activity/timeline`` REST endpoint.
"""

from __future__ import annotations

import asyncio
from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_bearer_token
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.graphql_client import get_graphql_client

logger = get_logger()


async def _fetch_timeline(
    *,
    account_id: str | None = None,
    contact_id: str | None = None,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
) -> dict[str, Any]:
    from app.endpoints.activity import (
        _fetch_emails_for_account,
        _fetch_emails_for_contact,
        _fetch_meetings_for_account,
        _fetch_meetings_for_contact,
        _resolve_account_id,
        _resolve_contact,
        _timeline_sort_key,
    )

    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="activity_timeline")
    bearer_token = get_bearer_token()

    requested_types = {t.strip().lower() for t in (types or []) if t.strip()}
    if not requested_types:
        requested_types = {"email", "meeting"}
    include_emails = "email" in requested_types
    include_meetings = "meeting" in requested_types

    contact_email: str | None = None
    scope: str
    scope_id: str

    try:
        if contact_id:
            contact_email, resolved_account_id = await _resolve_contact(
                client=client,
                contact_id=contact_id,
                bearer_token=bearer_token,
            )
            account_id = resolved_account_id
            scope = "contact"
            scope_id = contact_id
        elif account_id:
            account_id = await _resolve_account_id(
                client=client,
                account_id=account_id,
                bearer_token=bearer_token,
            )
            scope = "account"
            scope_id = account_id
        else:
            raise ToolError(
                "Provide exactly one of account_id or contact_id.",
                tool_name="activity_timeline",
            )
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(
            f"Failed to resolve timeline scope: {exc}",
            tool_name="activity_timeline",
        ) from exc

    fetch_coros: dict[str, Any] = {}
    if include_emails:
        fetch_coros["email"] = (
            _fetch_emails_for_contact(
                client=client,
                contact_email=contact_email,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
            if contact_email
            else _fetch_emails_for_account(
                client=client,
                account_id=account_id,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
        )
    if include_meetings and account_id:
        fetch_coros["meeting"] = (
            _fetch_meetings_for_contact(
                client=client,
                account_id=account_id,
                contact_email=contact_email,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
            if contact_email
            else _fetch_meetings_for_account(
                client=client,
                account_id=account_id,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
        )

    timeline = []
    if fetch_coros:
        results = await asyncio.gather(*fetch_coros.values(), return_exceptions=True)
        for domain, result in zip(fetch_coros.keys(), results, strict=True):
            if isinstance(result, Exception):
                logger.warning(f"Timeline {domain} fetch failed: {result}")
            else:
                timeline.extend(result)

    timeline.sort(key=_timeline_sort_key, reverse=True)
    items = timeline[:limit]

    return {
        "items": [item.model_dump(mode="json", exclude_none=True) for item in items],
        "total": len(timeline),
        "scope": scope,
        "scope_id": scope_id,
        "types": sorted(requested_types),
        "days": days,
    }


def _summarize_activity_timeline(result: dict, _tool_name: str) -> dict:
    items = result.get("items", [])
    return {
        "scope": result.get("scope"),
        "scope_id": result.get("scope_id"),
        "total": result.get("total", len(items)),
        "types": result.get("types", []),
        "preview": [
            {"type": it.get("type"), "title": it.get("title"), "timestamp": it.get("timestamp")}
            for it in items[:3]
            if isinstance(it, dict)
        ],
    }


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Activity Timeline",
    tags=["account", "activity", "timeline", "artifact"],
    group="Account Intelligence",
    icon="calendar",
    cache_ref=True,
    summarizer=_summarize_activity_timeline,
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
    cache_ref=True,
    summarizer=_summarize_activity_timeline,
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
    cache_ref=True,
    summarizer=_summarize_activity_timeline,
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
