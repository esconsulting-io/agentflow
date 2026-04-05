"""
Entity information tools — composite record detail + engagement context.

Registered to RecordsAgent, EmailsAgent, and MeetingsAgent.
Aggregates record detail, related records, and recent engagement
(emails, meetings with attendees) into single tool responses.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from tools.internal.graphql_helper import execute_graphql, extract_graphql_payload
from tools.records.records_tools import (
    GET_ACCOUNT_QUERY,
    GET_CONTACT_QUERY,
    GET_OPPORTUNITY_QUERY,
    SEARCH_SYNCLY_CONTACTS_QUERY,
    SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
    _require_non_empty_string,
)

logger = logging.getLogger(__name__)

ENGAGEMENT_EMAILS_QUERY = """\
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      hashedEmailId messageId threadId
      subject direction messageTimestamp preview
      from { email }
      to { email }
      cc { email }
    }
    pagination { total }
  }
}"""

ENGAGEMENT_MEETINGS_QUERY = """\
query SearchSynclyMeetings($input: SynclyMeetingSearchInput!) {
  searchSynclyMeetings(input: $input) {
    data {
      meetingId uuid name startDateTime endDateTime timezone
      source isRecurring isFullDay
      customFields
      accounts { accountId accountName }
    }
    pagination { total }
  }
}"""

ENGAGEMENT_MEETINGS_BATCH_QUERY = """\
query MeetingsByUuids($uuids: [ID!]!) {
  meetingsByUuids(uuids: $uuids) {
    uuid name startDateTime endDateTime timezone
    attendees { name email isInternal responseStatus }
  }
}"""


async def _noop_dict() -> dict[str, Any]:
    return {}


def _date_range_filter(field: str, days: int = 30) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    return [
        {"range": {field: {"gte": start.isoformat()}}},
        {"range": {field: {"lte": now.isoformat()}}},
    ]


async def _fetch_engagement(
    *,
    account_id: str | None,
    contact_email: str | None,
    tool_name: str,
) -> dict[str, Any]:
    """Fetch recent emails + meetings for an entity via searchSyncly* queries."""
    email_input: dict[str, Any] = {
        "sorting": {"field": "messageTimestamp", "order": "desc"},
        "limit": 5,
        "offset": 0,
    }
    if account_id:
        email_input["accountId"] = account_id
        email_input["filters"] = _date_range_filter("messageTimestamp")
    elif contact_email:
        contact_lower = contact_email.lower()
        email_input["filters"] = [
            *_date_range_filter("messageTimestamp"),
            {
                "bool": {
                    "should": [
                        {"term": {"from.email": contact_lower}},
                        {"term": {"to.email": contact_lower}},
                        {"term": {"cc.email": contact_lower}},
                    ],
                    "minimum_should_match": 1,
                }
            },
        ]
    else:
        return {"emails": [], "meetings": []}

    meeting_input: dict[str, Any] = {
        "sorting": {"field": "startDateTime", "order": "desc"},
        "limit": 5,
    }
    if account_id:
        meeting_input["accountId"] = account_id
        meeting_input["filters"] = _date_range_filter("startDateTime")

    email_resp, meeting_resp = await asyncio.gather(
        execute_graphql(
            "SearchSynclyEmails",
            ENGAGEMENT_EMAILS_QUERY,
            {"input": email_input},
            tool_name=tool_name,
        ),
        execute_graphql(
            "SearchSynclyMeetings",
            ENGAGEMENT_MEETINGS_QUERY,
            {"input": meeting_input},
            tool_name=tool_name,
        )
        if account_id
        else _noop_dict(),
    )

    email_payload = (email_resp.get("searchSynclyEmails") or {}) if isinstance(email_resp, dict) else {}
    meeting_payload = (meeting_resp.get("searchSynclyMeetings") or {}) if isinstance(meeting_resp, dict) else {}

    meetings = meeting_payload.get("data") or []
    meeting_uuids = [m["uuid"] for m in meetings if isinstance(m, dict) and m.get("uuid")]

    if meeting_uuids:
        batch_resp = await execute_graphql(
            "MeetingsByUuids",
            ENGAGEMENT_MEETINGS_BATCH_QUERY,
            {"uuids": meeting_uuids},
            tool_name=tool_name,
        )
        details = (batch_resp.get("meetingsByUuids") or []) if isinstance(batch_resp, dict) else []
        attendees_by_uuid = {
            d["uuid"]: d.get("attendees") or [] for d in details if isinstance(d, dict) and d.get("uuid")
        }
        for m in meetings:
            if isinstance(m, dict) and m.get("uuid") in attendees_by_uuid:
                m["attendees"] = attendees_by_uuid[m["uuid"]]

    return {
        "emails": email_payload.get("data") or [],
        "email_total_last_30d": (email_payload.get("pagination") or {}).get("total", 0),
        "meetings": meetings,
        "meeting_total_last_30d": (meeting_payload.get("pagination") or {}).get("total", 0),
    }


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "EmailsAgent", "MeetingsAgent"],
    name="get_contact_information",
    label="Get Contact Information",
    description=(
        "Get comprehensive information about a contact including profile details,"
        " associated account, and recent engagement (emails, meetings)."
        " Requires a contact UUID — use search_records to resolve a name or email first."
    ),
    tags=["records", "contacts", "information", "graphql"],
    group="Records",
    icon="user",
    source_type="records",
)
async def get_contact_information(contact_id: str) -> dict[str, Any]:
    """
    Get rich context about a contact for agent decision-making.

    Args:
        contact_id: Contact UUID from the warehouse. Use search_records to resolve a name or email first.
    """
    tool_name = "get_contact_information"
    normalized = _require_non_empty_string(contact_id, field_name="contact_id", tool_name=tool_name)

    contact_resp = await execute_graphql(
        "GetSynclyContact",
        GET_CONTACT_QUERY,
        {"contactId": normalized},
        tool_name=tool_name,
    )
    contact = extract_graphql_payload(contact_resp, "synclyContact", tool_name=tool_name)
    if contact is None:
        raise ToolError(f"No contact found for contact_id `{normalized}`", tool_name=tool_name)

    account_id = contact.get("accountId")
    contact_email = contact.get("email")

    account_task = (
        execute_graphql(
            "GetSynclyAccount",
            GET_ACCOUNT_QUERY,
            {"accountId": account_id},
            tool_name=tool_name,
        )
        if account_id
        else _noop_dict()
    )

    engagement_task = _fetch_engagement(
        account_id=account_id,
        contact_email=contact_email,
        tool_name=tool_name,
    )

    account_resp, engagement = await asyncio.gather(account_task, engagement_task)
    account = account_resp.get("synclyAccount") if isinstance(account_resp, dict) else None

    return {
        "contact": contact,
        "account": account,
        "engagement": engagement,
    }


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "EmailsAgent", "MeetingsAgent"],
    name="get_account_information",
    label="Get Account Information",
    description=(
        "Get comprehensive information about an account including profile, key contacts,"
        " open opportunities, and recent engagement (emails, meetings)."
        " Requires an account ID — use search_records to resolve a name or domain first."
    ),
    tags=["records", "accounts", "information", "graphql"],
    group="Records",
    icon="building_office",
    source_type="records",
)
async def get_account_information(account_id: str) -> dict[str, Any]:
    """
    Get rich context about an account for agent decision-making.

    Args:
        account_id: Account ID from the warehouse. Use search_records to resolve a name or domain first.
    """
    tool_name = "get_account_information"
    normalized = _require_non_empty_string(account_id, field_name="account_id", tool_name=tool_name)

    account_resp, contacts_resp, opps_resp, engagement = await asyncio.gather(
        execute_graphql(
            "GetSynclyAccount",
            GET_ACCOUNT_QUERY,
            {"accountId": normalized},
            tool_name=tool_name,
        ),
        execute_graphql(
            "SearchSynclyContacts",
            SEARCH_SYNCLY_CONTACTS_QUERY,
            {
                "input": {
                    "filters": {"bool": {"must": [{"term": {"accountId": normalized}}]}},
                    "limit": 10,
                }
            },
            tool_name=tool_name,
        ),
        execute_graphql(
            "SearchSynclyOpportunities",
            SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
            {
                "input": {
                    "filters": {
                        "bool": {
                            "must": [
                                {"term": {"accountId": normalized}},
                                {"term": {"isClosed": False}},
                            ]
                        }
                    },
                    "limit": 10,
                }
            },
            tool_name=tool_name,
        ),
        _fetch_engagement(account_id=normalized, contact_email=None, tool_name=tool_name),
        return_exceptions=True,
    )

    # Account query is fatal — re-raise if it failed
    if isinstance(account_resp, BaseException):
        raise account_resp


    account = extract_graphql_payload(account_resp, "synclyAccount", tool_name=tool_name)
    if account is None:
        raise ToolError(f"No account found for account_id `{normalized}`", tool_name=tool_name)

    # Gracefully degrade non-critical sub-queries.
    # Use Exception (not BaseException) so CancelledError / KeyboardInterrupt
    # propagate correctly during shutdown or timeout cancellation.
    warnings: list[str] = []

    for _label, val in [("contacts", contacts_resp), ("opportunities", opps_resp), ("engagement", engagement)]:
        if isinstance(val, BaseException) and not isinstance(val, Exception):
            raise val  # CancelledError, KeyboardInterrupt — must propagate

    if isinstance(contacts_resp, Exception):
        logger.warning("get_account_information: contacts sub-query failed for %s: %s", normalized, contacts_resp)
        warnings.append(f"contacts query failed: {contacts_resp}")
        contacts_resp = None

    if isinstance(opps_resp, Exception):
        logger.warning("get_account_information: opportunities sub-query failed for %s: %s", normalized, opps_resp)
        warnings.append(f"opportunities query failed: {opps_resp}")
        opps_resp = None

    if isinstance(engagement, Exception):
        logger.warning("get_account_information: engagement sub-query failed for %s: %s", normalized, engagement)
        warnings.append(f"engagement query failed: {engagement}")
        engagement = None

    contacts_payload = (contacts_resp.get("searchSynclyContacts") or {}) if isinstance(contacts_resp, dict) else {}
    opps_payload = (opps_resp.get("searchSynclyOpportunities") or {}) if isinstance(opps_resp, dict) else {}

    result: dict[str, Any] = {
        "account": account,
        "key_contacts": contacts_payload.get("data") or [],
        "open_opportunities": opps_payload.get("data") or [],
        "engagement": engagement,
    }
    if warnings:
        result["warnings"] = warnings
    return result


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "EmailsAgent", "MeetingsAgent"],
    name="get_opportunity_information",
    label="Get Opportunity Information",
    description=(
        "Get comprehensive information about an opportunity including deal details,"
        " associated account, contacts, and recent engagement (emails, meetings)."
        " Requires an opportunity UUID — use search_records to resolve a name first."
    ),
    tags=["records", "opportunities", "information", "graphql"],
    group="Records",
    icon="currency_dollar",
    source_type="records",
)
async def get_opportunity_information(opportunity_id: str) -> dict[str, Any]:
    """
    Get rich context about an opportunity for agent decision-making.

    Args:
        opportunity_id: Opportunity UUID from the warehouse. Use search_records to resolve a name first.
    """
    tool_name = "get_opportunity_information"
    normalized = _require_non_empty_string(opportunity_id, field_name="opportunity_id", tool_name=tool_name)

    opp_resp = await execute_graphql(
        "GetSynclyOpportunity",
        GET_OPPORTUNITY_QUERY,
        {"opportunityId": normalized},
        tool_name=tool_name,
    )
    opp = extract_graphql_payload(opp_resp, "synclyOpportunity", tool_name=tool_name)
    if opp is None:
        raise ToolError(f"No opportunity found for opportunity_id `{normalized}`", tool_name=tool_name)

    account_id = opp.get("accountId")

    account_task = (
        execute_graphql(
            "GetSynclyAccount",
            GET_ACCOUNT_QUERY,
            {"accountId": account_id},
            tool_name=tool_name,
        )
        if account_id
        else _noop_dict()
    )

    contacts_task = (
        execute_graphql(
            "SearchSynclyContacts",
            SEARCH_SYNCLY_CONTACTS_QUERY,
            {
                "input": {
                    "filters": {"bool": {"must": [{"term": {"accountId": account_id}}]}},
                    "limit": 10,
                }
            },
            tool_name=tool_name,
        )
        if account_id
        else _noop_dict()
    )

    engagement_task = _fetch_engagement(
        account_id=account_id,
        contact_email=None,
        tool_name=tool_name,
    )

    account_resp, contacts_resp, engagement = await asyncio.gather(
        account_task,
        contacts_task,
        engagement_task,
    )

    account = account_resp.get("synclyAccount") if isinstance(account_resp, dict) else None
    contacts_payload = (contacts_resp.get("searchSynclyContacts") or {}) if isinstance(contacts_resp, dict) else {}

    return {
        "opportunity": opp,
        "account": account,
        "contacts": contacts_payload.get("data") or [],
        "engagement": engagement,
    }
