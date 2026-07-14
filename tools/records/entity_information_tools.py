"""
Entity information tools — composite record detail + engagement context.

Registered to RecordsAgent, EmailsAgent, and MeetingsAgent.
Aggregates record detail, related records, and recent engagement
(emails, meetings with attendees) into single tool responses.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import validate_exact_string
from tools.emails.emails_tools import _compact_email
from tools.records.queries import (
    GET_ACCOUNT_QUERY,
    GET_CONTACT_QUERY,
    GET_OPPORTUNITY_QUERY,
    SEARCH_SYNCLY_CONTACTS_QUERY,
    SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
)
from tools.records.search import _compact_detail_record, _compact_search_record

logger = get_logger()

ENGAGEMENT_EMAILS_QUERY = """\
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId messageId threadId source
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


def _safe_error_message(error: Exception) -> str:
    return redact_text(str(error), max_chars=500)


def _warn_if_failed(
    *,
    tool_name: str,
    entity_id: str,
    label: str,
    value: Any,
    warnings: list[str],
) -> Any:
    if isinstance(value, BaseException) and not isinstance(value, Exception):
        raise value
    if not isinstance(value, Exception):
        return value

    message = _safe_error_message(value)
    logger.warning(
        "Entity information sub-query failed",
        data={
            "tool_name": tool_name,
            "entity_id": entity_id,
            "label": label,
            "error": message,
        },
    )
    warnings.append(f"{label} query failed: {message}")
    return None


def _date_range_filter(field: str, days: int = 30) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    return [
        {"range": {field: {"gte": start.isoformat()}}},
        {"range": {field: {"lte": now.isoformat()}}},
    ]


def _email_identity(email: dict[str, Any]) -> str:
    for key in ("emailId", "messageId", "threadId"):
        value = email.get(key)
        if isinstance(value, str) and value:
            return f"{key}:{value}"
    return "|".join(str(email.get(key) or "") for key in ("subject", "messageTimestamp", "direction"))


def _email_timestamp(email: dict[str, Any]) -> str:
    return str(email.get("messageTimestamp") or "")


def _merge_email_search_payloads(payloads: list[dict[str, Any]], *, limit: int) -> tuple[list[dict[str, Any]], int]:
    total = 0
    by_id: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        pagination = payload.get("pagination") or {}
        data = payload.get("data") or []
        total += pagination.get("total") if isinstance(pagination.get("total"), int) else len(data)
        for email in data:
            if isinstance(email, dict):
                by_id.setdefault(_email_identity(email), email)

    emails = sorted(by_id.values(), key=_email_timestamp, reverse=True)
    return emails[:limit], total


def _compact_meeting(meeting: dict[str, Any]) -> dict[str, Any]:
    accounts = [
        {
            key: value
            for key, value in {
                "account_id": account.get("accountId"),
                "account_name": account.get("accountName"),
            }.items()
            if value is not None
        }
        for account in meeting.get("accounts") or []
        if isinstance(account, dict)
    ]
    attendees = [
        {
            key: value
            for key, value in {
                "name": attendee.get("name"),
                "email": attendee.get("email"),
                "is_internal": attendee.get("isInternal"),
                "response_status": attendee.get("responseStatus"),
            }.items()
            if value is not None
        }
        for attendee in meeting.get("attendees") or []
        if isinstance(attendee, dict)
    ]
    return {
        key: value
        for key, value in {
            "meeting_id": meeting.get("meetingId"),
            "uuid": meeting.get("uuid"),
            "name": meeting.get("name"),
            "start_date_time": meeting.get("startDateTime"),
            "end_date_time": meeting.get("endDateTime"),
            "timezone": meeting.get("timezone"),
            "source": meeting.get("source"),
            "is_recurring": meeting.get("isRecurring"),
            "is_full_day": meeting.get("isFullDay"),
            "accounts": accounts,
            "attendees": attendees,
        }.items()
        if value is not None
    }


def _compact_engagement(engagement: Any) -> Any:
    if not isinstance(engagement, dict):
        return engagement
    return {
        **engagement,
        "emails": [
            _compact_email(email, include_body=False)
            for email in engagement.get("emails") or []
            if isinstance(email, dict)
        ],
        "meetings": [
            _compact_meeting(meeting) for meeting in engagement.get("meetings") or [] if isinstance(meeting, dict)
        ],
    }


async def _fetch_engagement(
    *,
    account_id: str | None,
    contact_email: str | None,
    tool_name: str,
) -> dict[str, Any]:
    """Fetch recent emails + meetings for an entity via searchSyncly* queries."""
    account_id = str(account_id).strip() if account_id is not None else None
    contact_email = str(contact_email).strip().lower() if contact_email else None

    email_base_input: dict[str, Any] = {
        "sorting": {"field": "messageTimestamp", "order": "desc"},
        "limit": 10 if contact_email else 5,
        "offset": 0,
        "days": 30,
    }
    if account_id:
        email_base_input["accountId"] = account_id

    if not account_id and not contact_email:
        return {"emails": [], "meetings": []}

    if contact_email:
        email_inputs = [
            {**email_base_input, "senderEmails": [contact_email]},
            {**email_base_input, "recipientEmails": [contact_email]},
        ]
    else:
        email_inputs = [email_base_input]

    meeting_input: dict[str, Any] = {
        "sorting": {"field": "startDateTime", "order": "desc"},
        "limit": 25 if contact_email else 5,
        "filters": _date_range_filter("startDateTime"),
    }
    if account_id:
        meeting_input["accountId"] = account_id
    fetch_meetings = bool(account_id or contact_email)

    email_responses, meeting_resp = await asyncio.gather(
        asyncio.gather(
            *[
                execute_graphql(
                    "SearchSynclyEmails",
                    ENGAGEMENT_EMAILS_QUERY,
                    {"input": email_input},
                    tool_name=tool_name,
                )
                for email_input in email_inputs
            ]
        ),
        execute_graphql(
            "SearchSynclyMeetings",
            ENGAGEMENT_MEETINGS_QUERY,
            {"input": meeting_input},
            tool_name=tool_name,
        )
        if fetch_meetings
        else _noop_dict(),
    )

    email_payloads = [
        response.get("searchSynclyEmails") or {} for response in email_responses if isinstance(response, dict)
    ]
    meeting_payload = (meeting_resp.get("searchSynclyMeetings") or {}) if isinstance(meeting_resp, dict) else {}
    emails, email_total = _merge_email_search_payloads(email_payloads, limit=5)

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

    if contact_email:
        meetings = [
            meeting
            for meeting in meetings
            if any(
                str(attendee.get("email") or "").lower() == contact_email
                for attendee in meeting.get("attendees") or []
                if isinstance(attendee, dict)
            )
        ][:5]

    return {
        "emails": emails,
        "email_total_last_30d": email_total,
        "meetings": meetings,
        "meeting_total_last_30d": (
            len(meetings) if contact_email else (meeting_payload.get("pagination") or {}).get("total", 0)
        ),
    }


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "EmailsAgent", "MeetingsAgent"],
    name="get_contact_information",
    cache="threshold",
    label="Get Contact Information",
    description=(
        "Get comprehensive information about a contact including profile details,"
        " associated account, and recent engagement (emails, meetings)."
        " Adds account and engagement context; use get_record for raw field values."
        " Requires a contact UUID — use search_records to resolve a name or email first."
    ),
    tags=["records", "contacts", "information", "graphql"],
    group="Records",
    icon="user",
    source_type="records",
)
async def get_contact_information(contact_id: str, include_source_record: bool = False) -> dict[str, Any]:
    """
    Get rich context about a contact for agent decision-making.

    Args:
        contact_id: Contact UUID from the warehouse. Use search_records to resolve a name or email first.
        include_source_record: Include the raw source_record blob. Defaults to false to keep responses compact.
    """
    tool_name = "get_contact_information"
    contact_id = validate_exact_string(contact_id, field_name="contact_id", tool_name=tool_name)

    contact_resp = await execute_graphql(
        "GetSynclyContact",
        GET_CONTACT_QUERY,
        {"contactId": contact_id},
        tool_name=tool_name,
    )
    contact = extract_graphql_payload(contact_resp, "synclyContact", tool_name=tool_name)
    if contact is None:
        raise ToolError(f"No contact found for contact_id `{contact_id}`", tool_name=tool_name)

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

    account_resp, engagement = await asyncio.gather(account_task, engagement_task, return_exceptions=True)
    warnings: list[str] = []
    account_resp = _warn_if_failed(
        tool_name=tool_name,
        entity_id=contact_id,
        label="account",
        value=account_resp,
        warnings=warnings,
    )
    engagement = _warn_if_failed(
        tool_name=tool_name,
        entity_id=contact_id,
        label="engagement",
        value=engagement,
        warnings=warnings,
    )
    account = account_resp.get("synclyAccount") if isinstance(account_resp, dict) else None

    result = {
        "contact": _compact_detail_record("contacts", contact, include_source_record=include_source_record),
        "account": _compact_detail_record("accounts", account, include_source_record=include_source_record)
        if isinstance(account, dict)
        else None,
        "engagement": _compact_engagement(engagement),
    }
    if warnings:
        result["warnings"] = warnings
    return result


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "EmailsAgent", "MeetingsAgent"],
    name="get_account_information",
    cache="always",
    label="Get Account Information",
    description=(
        "Get comprehensive information about an account including profile, key contacts,"
        " open opportunities, and recent engagement (emails, meetings)."
        " Adds contacts, opportunities, and engagement context; use get_record for raw field values."
        " Requires an account ID — use search_records to resolve a name or domain first."
    ),
    tags=["records", "accounts", "information", "graphql"],
    group="Records",
    icon="building_office",
    source_type="records",
)
async def get_account_information(account_id: str, include_source_record: bool = False) -> dict[str, Any]:
    """
    Get rich context about an account for agent decision-making.

    Args:
        account_id: Account ID from the warehouse. Use search_records to resolve a name or domain first.
        include_source_record: Include the raw source_record blob. Defaults to false to keep responses compact.
    """
    tool_name = "get_account_information"
    account_id = validate_exact_string(account_id, field_name="account_id", tool_name=tool_name)

    account_resp, contacts_resp, opps_resp, engagement = await asyncio.gather(
        execute_graphql(
            "GetSynclyAccount",
            GET_ACCOUNT_QUERY,
            {"accountId": account_id},
            tool_name=tool_name,
        ),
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
        ),
        execute_graphql(
            "SearchSynclyOpportunities",
            SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
            {
                "input": {
                    "filters": {
                        "bool": {
                            "must": [
                                {"term": {"accountId": account_id}},
                                {"term": {"isClosed": False}},
                            ]
                        }
                    },
                    "limit": 10,
                }
            },
            tool_name=tool_name,
        ),
        _fetch_engagement(account_id=account_id, contact_email=None, tool_name=tool_name),
        return_exceptions=True,
    )

    # Account query is fatal — re-raise if it failed
    if isinstance(account_resp, BaseException):
        raise account_resp

    account = extract_graphql_payload(account_resp, "synclyAccount", tool_name=tool_name)
    if account is None:
        raise ToolError(f"No account found for account_id `{account_id}`", tool_name=tool_name)

    warnings: list[str] = []
    contacts_resp = _warn_if_failed(
        tool_name=tool_name,
        entity_id=account_id,
        label="contacts",
        value=contacts_resp,
        warnings=warnings,
    )
    opps_resp = _warn_if_failed(
        tool_name=tool_name,
        entity_id=account_id,
        label="opportunities",
        value=opps_resp,
        warnings=warnings,
    )
    engagement = _warn_if_failed(
        tool_name=tool_name,
        entity_id=account_id,
        label="engagement",
        value=engagement,
        warnings=warnings,
    )

    contacts_payload = (contacts_resp.get("searchSynclyContacts") or {}) if isinstance(contacts_resp, dict) else {}
    opps_payload = (opps_resp.get("searchSynclyOpportunities") or {}) if isinstance(opps_resp, dict) else {}

    result: dict[str, Any] = {
        "account": _compact_detail_record(
            "accounts",
            account,
            include_source_record=include_source_record,
        ),
        "key_contacts": [
            _compact_search_record("contacts", contact)
            for contact in contacts_payload.get("data") or []
            if isinstance(contact, dict)
        ],
        "open_opportunities": [
            _compact_search_record("opportunities", opportunity)
            for opportunity in opps_payload.get("data") or []
            if isinstance(opportunity, dict)
        ],
        "engagement": _compact_engagement(engagement),
    }
    if warnings:
        result["warnings"] = warnings
    return result


@depends_on_client("graphql")
@tool(
    agent=["RecordsAgent", "EmailsAgent", "MeetingsAgent"],
    name="get_opportunity_information",
    cache="threshold",
    label="Get Opportunity Information",
    description=(
        "Get comprehensive information about an opportunity including deal details,"
        " associated account, contacts, and recent engagement (emails, meetings)."
        " Adds account, contacts, and engagement context; use get_record for raw field values."
        " Requires an opportunity UUID — use search_records to resolve a name first."
    ),
    tags=["records", "opportunities", "information", "graphql"],
    group="Records",
    icon="currency_dollar",
    source_type="records",
)
async def get_opportunity_information(opportunity_id: str, include_source_record: bool = False) -> dict[str, Any]:
    """
    Get rich context about an opportunity for agent decision-making.

    Args:
        opportunity_id: Opportunity UUID from the warehouse. Use search_records to resolve a name first.
        include_source_record: Include the raw source_record blob. Defaults to false to keep responses compact.
    """
    tool_name = "get_opportunity_information"
    opportunity_id = validate_exact_string(opportunity_id, field_name="opportunity_id", tool_name=tool_name)

    opp_resp = await execute_graphql(
        "GetSynclyOpportunity",
        GET_OPPORTUNITY_QUERY,
        {"opportunityId": opportunity_id},
        tool_name=tool_name,
    )
    opp = extract_graphql_payload(opp_resp, "synclyOpportunity", tool_name=tool_name)
    if opp is None:
        raise ToolError(f"No opportunity found for opportunity_id `{opportunity_id}`", tool_name=tool_name)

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
        return_exceptions=True,
    )
    warnings: list[str] = []
    account_resp = _warn_if_failed(
        tool_name=tool_name,
        entity_id=opportunity_id,
        label="account",
        value=account_resp,
        warnings=warnings,
    )
    contacts_resp = _warn_if_failed(
        tool_name=tool_name,
        entity_id=opportunity_id,
        label="contacts",
        value=contacts_resp,
        warnings=warnings,
    )
    engagement = _warn_if_failed(
        tool_name=tool_name,
        entity_id=opportunity_id,
        label="engagement",
        value=engagement,
        warnings=warnings,
    )

    account = account_resp.get("synclyAccount") if isinstance(account_resp, dict) else None
    contacts_payload = (contacts_resp.get("searchSynclyContacts") or {}) if isinstance(contacts_resp, dict) else {}

    result = {
        "opportunity": _compact_detail_record(
            "opportunities",
            opp,
            include_source_record=include_source_record,
        ),
        "account": _compact_detail_record("accounts", account, include_source_record=include_source_record)
        if isinstance(account, dict)
        else None,
        "contacts": [
            _compact_search_record("contacts", contact)
            for contact in contacts_payload.get("data") or []
            if isinstance(contact, dict)
        ],
        "engagement": _compact_engagement(engagement),
    }
    if warnings:
        result["warnings"] = warnings
    return result
