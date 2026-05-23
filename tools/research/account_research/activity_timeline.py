"""
Activity timeline tools for fetching interleaved email + meeting activity.

Provides ``get_account_activity_timeline``, ``get_contact_activity_timeline``,
and ``get_opportunity_activity_timeline`` that reuse the same data-fetching
logic as the ``/api/activity/timeline`` REST endpoint.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_bearer_token
from framework.exceptions import ToolError
from framework.services.activity_timeline_service import ActivityTimelineError, fetch_activity_timeline
from framework.services.graphql_client import get_graphql_client
from tools.research.validation import require_int_range

_ALLOWED_ACTIVITY_TYPES = {"email", "meeting"}
_DEFAULT_DAYS = 60
_DEFAULT_LIMIT = 20
_MAX_SYNC_RECORD_ID_CHARS = 512
ActivityType = Literal["email", "meeting"]
SynclyRecordId = Annotated[str, Field(min_length=1, max_length=_MAX_SYNC_RECORD_ID_CHARS)]
ActivityTypes = Annotated[list[ActivityType], Field(min_length=1, max_length=len(_ALLOWED_ACTIVITY_TYPES))]
TimelineDays = Annotated[int, Field(ge=1, le=365)]
TimelineLimit = Annotated[int, Field(ge=1, le=100)]


async def _fetch_timeline(
    *,
    account_id: str | None = None,
    contact_id: str | None = None,
    types: ActivityTypes | None = None,
    days: int = _DEFAULT_DAYS,
    limit: int = _DEFAULT_LIMIT,
) -> dict[str, Any]:
    types, days, limit = _validate_timeline_inputs(types=types, days=days, limit=limit)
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


def _validate_timeline_inputs(
    *,
    types: list[ActivityType] | None,
    days: int,
    limit: int,
) -> tuple[list[ActivityType] | None, int, int]:
    return (
        _validate_activity_types(types),
        _require_activity_int_range(days, minimum=1, maximum=365, field_name="days"),
        _require_activity_int_range(limit, minimum=1, maximum=100, field_name="limit"),
    )


def _validate_activity_types(types: list[ActivityType] | None) -> list[ActivityType] | None:
    if types is None:
        return None
    if not isinstance(types, list) or not types:
        raise ToolError(
            "Activity timeline types must be a non-empty list containing only 'email' and/or 'meeting'.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )

    validated: list[ActivityType] = []
    seen: set[ActivityType] = set()
    invalid: list[Any] = []
    duplicates: list[ActivityType] = []
    for activity_type in types:
        if activity_type not in _ALLOWED_ACTIVITY_TYPES:
            invalid.append(activity_type)
            continue
        if activity_type in seen:
            duplicates.append(activity_type)
            continue
        seen.add(activity_type)
        validated.append(activity_type)

    if invalid:
        allowed = ", ".join(sorted(_ALLOWED_ACTIVITY_TYPES))
        raise ToolError(
            f"Unsupported activity timeline type(s): {', '.join(str(item) for item in invalid)}. "
            f"Allowed types: {allowed}.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    if duplicates:
        raise ToolError(
            f"Duplicate activity timeline type(s): {', '.join(duplicates)}.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    return validated


def _require_activity_int_range(value: Any, *, minimum: int, maximum: int, field_name: str) -> int:
    try:
        return require_int_range(value, minimum=minimum, maximum=maximum, field_name=field_name)
    except ValueError as exc:
        raise ToolError(
            f"Activity timeline {exc}.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        ) from exc


def _require_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError(
            f"{field_name} is required.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    if value != value.strip():
        raise ToolError(
            f"{field_name} cannot contain surrounding whitespace.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    if len(value) > _MAX_SYNC_RECORD_ID_CHARS:
        raise ToolError(
            f"{field_name} cannot exceed {_MAX_SYNC_RECORD_ID_CHARS} characters.",
            tool_name="activity_timeline",
            error_type="VALIDATION_ERROR",
        )
    return value


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    label="Get Account Activity Timeline",
    tags=["account", "activity", "timeline", "artifact"],
    group="Account Intelligence",
    icon="calendar",
)
async def get_account_activity_timeline(
    account_id: SynclyRecordId,
    types: ActivityTypes | None = None,
    days: TimelineDays = _DEFAULT_DAYS,
    limit: TimelineLimit = _DEFAULT_LIMIT,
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
    account_id = _require_id(account_id, "account_id")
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
    contact_id: SynclyRecordId,
    types: ActivityTypes | None = None,
    days: TimelineDays = _DEFAULT_DAYS,
    limit: TimelineLimit = _DEFAULT_LIMIT,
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
    contact_id = _require_id(contact_id, "contact_id")
    return await _fetch_timeline(
        contact_id=contact_id,
        types=types,
        days=days,
        limit=limit,
    )


async def _resolve_opportunity_account_id(opportunity_id: str) -> str:
    """Look up the parent account id for a Syncly opportunity."""
    from tools.records.queries import GET_OPPORTUNITY_QUERY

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
    opportunity_id: SynclyRecordId,
    types: ActivityTypes | None = None,
    days: TimelineDays = _DEFAULT_DAYS,
    limit: TimelineLimit = _DEFAULT_LIMIT,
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
    opportunity_id = _require_id(opportunity_id, "opportunity_id")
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
