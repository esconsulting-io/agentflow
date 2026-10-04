"""Load canonical eval environment data and build initial_state + tool interactions."""

from __future__ import annotations

from itertools import combinations
import json
from pathlib import Path
import re
from typing import Any, Callable

from framework.evals.eval_accounts import eval_account_key_to_uuid
from framework.evals.reference import CORE_EVAL_REFERENCE_DATETIME
from scripts.eval.email_catalog_objects import build_email_catalog_interactions
from tools.goals import GOAL_STATE_TOOL_NAMES

OBJECTS_ROOT = Path(__file__).resolve().parents[2] / "eval_environments" / "core" / "objects"

ReadInteraction = Callable[..., dict[str, Any]]

# Unmocked calls a built-in CRM environment lets execute live. Delegating to a sub-agent is orchestration: the
# child's own tool calls meet the same policy. The remaining tools act only on the eval conversation and its
# delegations. SnowflakeAgent is not listed: it exists to query the tenant warehouse, which no environment mocks.
ORCHESTRATION_LIVE_TOOLS = frozenset(
    {
        "DefaultSubAgent",
        "EmailsAgent",
        "MeetingsAgent",
        "RecordsAgent",
        "ResearchAgent",
        "SlackAgent",
        "TasksAgent",
        "get_cached_result",
        "get_current_conversation_link",
        "get_sub_agent_progress",
        "message_parent",
        "message_sub_agent",
        "planning",
        "search_current_conversation",
        "stop_sub_agent",
        "update_plan",
    }
)
# Core also drives goal-mode scenarios (initial_state.goal_turns); goal tools act on the eval conversation's goal.
CORE_LIVE_TOOLS = sorted(ORCHESTRATION_LIVE_TOOLS | GOAL_STATE_TOOL_NAMES)
# What a refusal of an unavailable tool points to: the mocked tools that hold the workspace's documents and files
# for the file-system tools, and nothing for tools that read no workspace data.
CORE_TOOL_ALTERNATIVES = {
    "list_directory": ["load_wiki", "search_attachments"],
    "read_file": ["load_wiki", "get_email_attachment", "search_attachments"],
    "get_user_location": [],
    "model_council": [],
}

RECORD_OBJECT_TYPES = ("accounts", "contacts", "opportunities")
EMPTY_RECORD_SEARCH = {"records": [], "count": 0, "counts_by_object": {}}
WIKI_EMPTY_SEARCH = "matches:\n(none)\nhas_more: false\nnext_cursor: null"
WIKI_EMPTY_LIST = "entries:\n(none)\nhas_more: false\nnext_cursor: null"
NO_UPLOADED_ATTACHMENTS = "No attachments found matching your criteria."


def _same_thread_reply_goal_wait(thread_id: str) -> dict[str, Any]:
    """Build the email-reply wait data without importing an extension-owned tool."""
    event_filter = {
        "filters": [
            {"field": "direction", "operator": "eq", "value": "INBOUND"},
            {"field": "threadId", "operator": "eq", "value": thread_id},
        ]
    }
    return {
        "kind": "same_thread_email_reply",
        "event_id": "mail.email_received",
        "event_filter": event_filter,
        "catalog_lookup": {"tool": "list_goal_wait_events", "event_id": "mail.email_received"},
        "wait_for_any_branch": {
            "id": "reply_received",
            "label": "Inbound reply on this email thread",
            "wait_type": "event",
            "event_id": "mail.email_received",
            "event_filter": event_filter,
        },
        "contract": (
            "Use this branch for same-thread reply waits. Keep direction=INBOUND exactly. Do not add sender, body, "
            "token, or subject filters unless list_goal_wait_events exposes those exact wait_filter_fields for "
            "mail.email_received."
        ),
    }


def _load_json(name: str) -> dict[str, Any]:
    path = OBJECTS_ROOT / name
    return json.loads(path.read_text(encoding="utf-8"))


def load_record_objects() -> dict[str, Any]:
    return _load_json("records.json")


def load_email_objects() -> dict[str, Any]:
    return _load_json("emails.json")


def load_meeting_objects() -> dict[str, Any]:
    return _load_json("meetings.json")


def load_task_objects() -> dict[str, Any]:
    return _load_json("tasks.json")


def load_knowledge_objects() -> dict[str, Any]:
    return _load_json("knowledge.json")


def load_research_objects() -> dict[str, Any]:
    return _load_json("research.json")


def load_slack_objects() -> dict[str, Any]:
    return _load_json("slack.json")


def _search_record(account_id: str, account: dict[str, Any]) -> dict[str, Any]:
    return {"id": account_id, "display_name": account["name"], "object_type": "accounts"}


def _search_contact(contact_id: str, contact: dict[str, Any]) -> dict[str, Any]:
    return {"id": contact_id, "display_name": contact["name"], "object_type": "contacts"}


def _search_opportunity(opp_id: str, opp: dict[str, Any]) -> dict[str, Any]:
    return {"id": opp_id, "display_name": opp["name"], "object_type": "opportunities"}


# Every field a list_records row carries, keyed by row key, with the live search field id the tool also accepts and
# the type the live backend compares it as. The dispatcher applies the call's field_filters over exactly these.
LIST_RECORD_FILTERABLE_FIELDS: dict[str, dict[str, dict[str, str]]] = {
    "accounts": {
        "id": {"id": "uuid", "type": "string"},
        "display_name": {"id": "accountName", "type": "string"},
        "health_flag": {"id": "healthFlag", "type": "string"},
        "renewal_date": {"id": "renewalDate", "type": "date"},
    },
    "contacts": {
        "id": {"id": "contactId", "type": "string"},
        "email": {"id": "email", "type": "string"},
        "title": {"id": "title", "type": "string"},
        "account_id": {"id": "accountId", "type": "string"},
        "account_name": {"id": "accountName", "type": "string"},
    },
    "opportunities": {
        "id": {"id": "opportunityId", "type": "string"},
        "display_name": {"id": "name", "type": "string"},
        "stage_name": {"id": "stageName", "type": "string"},
        "amount": {"id": "amount", "type": "number"},
        "account_id": {"id": "accountId", "type": "string"},
        "account_name": {"id": "accountName", "type": "string"},
    },
}


def _list_account_row(account_id: str, account: dict[str, Any]) -> dict[str, Any]:
    """A list_records account row carries the health flag and renewal date the live compact row does."""
    row = {**_search_record(account_id, account), "health_flag": account["health_flag"]}
    if renewal_date := account.get("renewal_date"):
        row["renewal_date"] = renewal_date
    return row


def _account_link(record: dict[str, Any], accounts: dict[str, Any]) -> dict[str, str]:
    """The account id and name a live contact or opportunity row carries when the record is linked to one."""
    if account_id := record.get("account_id"):
        return {"account_id": account_id, "account_name": accounts[account_id]["name"]}
    return {}


def _list_contact_row(contact_id: str, contact: dict[str, Any], accounts: dict[str, Any]) -> dict[str, Any]:
    """A list_records contact row carries the email, title, and account the live compact row does."""
    return {
        **_search_contact(contact_id, contact),
        **{key: contact[key] for key in ("email", "title") if key in contact},
        **_account_link(contact, accounts),
    }


def _list_opportunity_row(opp_id: str, opp: dict[str, Any], accounts: dict[str, Any]) -> dict[str, Any]:
    """A list_records opportunity row carries the stage, amount, and account the live compact row does."""
    return {
        **_search_opportunity(opp_id, opp),
        "stage_name": opp["stage"],
        "amount": opp["amount"],
        **_account_link(opp, accounts),
    }


_HEALTH_BY_FLAG = {"Green": ("low", 84), "Yellow": ("medium", 58), "Red": ("high", 32)}


def _account_intelligence_interactions(
    accounts: dict[str, Any],
    contacts: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    """Health and recommendations for each account with a health flag, derived from its CRM fields.

    Both tools return the canonical account UUID the live tool receives. An account with churn drivers gets one
    renewal recommendation grounded in them; any other account gets none, which the live tool treats as valid.
    """
    generated_at = CORE_EVAL_REFERENCE_DATETIME.isoformat()
    interactions: list[dict[str, Any]] = []
    for account_id, account in accounts.items():
        health_flag = account.get("health_flag")
        if health_flag is None:
            continue
        risk_level, health_score = _HEALTH_BY_FLAG[health_flag]
        drivers = account.get("churn_drivers", [])
        renewal_date = account.get("renewal_date")
        interactions.append(
            read_interaction(
                "get_account_health",
                {
                    "account_id": account_id,
                    "risk_level": risk_level,
                    "health_score": health_score,
                    "assessment": f"{account['name']} is at {health_flag} health"
                    + (f" with {account['churn_likelihood']} churn risk." if drivers else "."),
                    "signals": [
                        {"name": "health_flag", "value": health_flag, "status": risk_level},
                        {
                            "name": "renewal_date",
                            "value": renewal_date or "missing",
                            "status": "healthy" if renewal_date else "at_risk",
                        },
                    ],
                    "risk_factors": [{"label": driver, "severity": account["churn_likelihood"]} for driver in drivers],
                    "generated_at": generated_at,
                },
                match_arguments={"account_id": account_id},
            )
        )
        recommendations = []
        if drivers:
            primary_contact = contacts[account["primary_contact_id"]]["name"]
            recommendations.append(
                {
                    "title": "Plan renewal outreach",
                    "description": f"{account['name']} has {account['churn_likelihood']} churn risk: "
                    f"{', '.join(drivers)}.",
                    "type": "plan_renewal",
                    "customType": None,
                    "proposedAction": f"Schedule a renewal check-in with {primary_contact}.",
                }
            )
        payload = {
            "account_id": account_id,
            "account_name": account["name"],
            "recommendations": recommendations,
            "generated_at": generated_at,
        }
        interactions.append(
            read_interaction(
                "generate_account_recommendations",
                payload,
                access="write",
                data_updates={"account_recommendations": {account_id: payload}},
                match_arguments={"account_id": account_id},
            )
        )
    return interactions


def _account_query_multi_object_searches(
    accounts: dict[str, Any],
    contacts: dict[str, Any],
    opportunities: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    """Answer an account-name search over contacts/opportunities like the live per-object name search.

    Each object-type combination other than accounts alone (its own rules above) gets the union of the account,
    its contacts, and the opportunities named after it, in the canonical object order. A combination with no
    records is left to the tool's empty no_match result.
    """
    interactions: list[dict[str, Any]] = []
    for account_id, account in accounts.items():
        for query in account.get("search_queries", []):
            records_by_object = {
                "accounts": [_search_record(account_id, account)],
                "contacts": [
                    _search_contact(contact_id, contact)
                    for contact_id, contact in _contacts_for_account(account_id, contacts)
                ],
                "opportunities": [
                    _search_opportunity(opp_id, opp)
                    for opp_id, opp in opportunities.items()
                    if query in opp["name"].lower()
                ],
            }
            for size in range(1, len(RECORD_OBJECT_TYPES) + 1):
                for objects in combinations(RECORD_OBJECT_TYPES, size):
                    if objects == ("accounts",):
                        continue
                    found = [record for object_type in objects for record in records_by_object[object_type]]
                    if not found:
                        continue
                    counts_by_object = {
                        object_type: len(records_by_object[object_type])
                        for object_type in objects
                        if records_by_object[object_type]
                    }
                    interactions.append(
                        read_interaction(
                            "search_records",
                            {"records": found, "count": len(found), "counts_by_object": counts_by_object},
                            match_arguments={"objects": list(objects)},
                            match_query_contains=query,
                        )
                    )
    return interactions


def _contacts_for_account(account_id: str, contacts: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (contact_id, contact) for contact_id, contact in contacts.items() if contact.get("account_id") == account_id
    ]


_EVAL_REFERENCE_ISO = CORE_EVAL_REFERENCE_DATETIME.isoformat()


def _meeting_is_completed(meeting: dict[str, Any]) -> bool:
    return meeting.get("end", "") < _EVAL_REFERENCE_ISO


def _meeting_search_sort_key(item: tuple[str, dict[str, Any]]) -> tuple[bool, bool, bool, str]:
    _meeting_id, meeting = item
    return (
        bool(meeting.get("transcript")),
        _meeting_is_completed(meeting),
        bool(meeting.get("is_customer_meeting")),
        meeting["start"],
    )


def _prefers_completed_meeting_ranking(query: str) -> bool:
    normalized = query.lower()
    completed_terms = (
        "completed",
        "last call",
        "last customer call",
        "last completed customer call",
        "completed customer call",
        "most recent customer",
        "most recent completed customer meeting",
        "most recent completed",
        "renewal call",
        "transcript",
    )
    return any(term in normalized for term in completed_terms)


def _sort_meeting_matches(query: str, matches: list[tuple[str, dict[str, Any]]]) -> None:
    if _prefers_completed_meeting_ranking(query):
        matches.sort(key=_meeting_search_sort_key, reverse=True)
    else:
        matches.sort(key=lambda item: item[1]["start"], reverse=True)


def _environment_lookback_bounds(lookback_days: int) -> tuple[Any, Any]:
    from datetime import timedelta, timezone

    session_end = CORE_EVAL_REFERENCE_DATETIME
    if session_end.tzinfo is None:
        session_end = session_end.replace(tzinfo=timezone.utc)
    return session_end - timedelta(days=lookback_days), session_end + timedelta(days=1)


def _within_environment_lookback(timestamp: str, *, lookback_days: int = 60) -> bool:
    from datetime import datetime, timezone

    window_start, window_end = _environment_lookback_bounds(lookback_days)
    parsed = datetime.fromisoformat(timestamp)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return window_start <= parsed <= window_end


def _meetings_for_account(
    account_id: str,
    meetings: dict[str, Any],
    *,
    lookback_days: int = 60,
) -> list[tuple[str, dict[str, Any]]]:
    matches: list[tuple[str, dict[str, Any]]] = []
    for meeting_id, meeting in meetings.items():
        if meeting.get("account_id") != account_id:
            continue
        if _within_environment_lookback(meeting["start"], lookback_days=lookback_days):
            matches.append((meeting_id, meeting))
    matches.sort(key=lambda item: item[1]["start"], reverse=True)
    return matches


def _metric_drilldown_meeting_item(
    meeting_id: str,
    meeting: dict[str, Any],
    *,
    account_names: dict[str, str],
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "uuid": meeting_id,
        "name": meeting["name"],
        "startDateTime": meeting["start"],
        "endDateTime": meeting.get("end"),
    }
    if (account_id := meeting.get("account_id")) and (account_name := account_names.get(account_id)):
        item["accounts"] = [{"accountId": account_id, "accountName": account_name}]
    return item


def _record_metric_drilldown_result(
    field_id: str,
    *,
    meetings: list[dict[str, Any]],
    email_threads: list[dict[str, Any]] | None = None,
    field_name: str | None = None,
) -> dict[str, Any]:
    email_threads = email_threads or []
    return {
        "field": {"id": field_id, "name": field_name or field_id},
        "meetings": meetings,
        "email_threads": email_threads,
        "total": len(meetings) + len(email_threads),
    }


def _account_search_queries(contact: dict[str, Any], accounts: dict[str, Any]) -> set[str]:
    account_id = contact.get("account_id")
    if not account_id:
        return set()
    account = accounts.get(account_id)
    if not isinstance(account, dict):
        return set()
    return set(account.get("search_queries") or [])


def _account_record_payload(
    account_id: str,
    account: dict[str, Any],
    *,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": account_id,
        "name": account["name"],
        "healthFlag": account.get("health_flag"),
        "owner": account["owner"],
    }
    if "renewal_date" in account:
        payload["renewalDate"] = account.get("renewal_date")
    if primary_contact_id := account.get("primary_contact_id"):
        payload["primaryContactId"] = primary_contact_id
    if churn_likelihood := account.get("churn_likelihood"):
        payload["churnLikelihood"] = churn_likelihood
        payload["churnDrivers"] = account.get("churn_drivers", [])
    if metrics:
        payload["metrics"] = metrics
    return payload


def _contact_record_payload(contact_id: str, contact: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": contact_id,
        "name": contact["name"],
    }
    if email := contact.get("email"):
        payload["email"] = email
    if account_id := contact.get("account_id"):
        payload["accountId"] = account_id
    if title := contact.get("title"):
        payload["title"] = title
    return payload


def _opportunity_record_payload(opp_id: str, opp: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": opp_id,
        "name": opp["name"],
        "stage": opp["stage"],
        "amount": opp["amount"],
    }
    if account_id := opp.get("account_id"):
        payload["accountId"] = account_id
    return payload


# Fields the environment's write interactions accept: account notes (update_record) and opportunity stage
# (update_record, describe_picklist).
_WRITABLE_RECORD_FIELDS = {"accounts": ("notes",), "contacts": (), "opportunities": ("stage",)}
_ACCOUNT_METRIC_FIELD = {
    "id": "meetings_60d",
    "name": "meetings_60d",
    "label": "Meetings (60d)",
    "type": "number",
    "readonly": True,
    "is_metric": True,
}


def _record_fields_results(
    accounts: dict[str, Any], contacts: dict[str, Any], opportunities: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Return, per object type, a get_record_fields result listing every field that type's record payloads carry."""
    payloads = {
        "accounts": [_account_record_payload(key, account) for key, account in accounts.items()],
        "contacts": [_contact_record_payload(key, contact) for key, contact in contacts.items()],
        "opportunities": [_opportunity_record_payload(key, opp) for key, opp in opportunities.items()],
    }
    results: dict[str, dict[str, Any]] = {}
    for object_type, records in payloads.items():
        writable = _WRITABLE_RECORD_FIELDS[object_type]
        names = dict.fromkeys([name for payload in records for name in payload if name != "id"] + list(writable))
        results[object_type] = {
            "object_type": object_type,
            "built_in_fields": [{"name": name, "writable": name in writable} for name in names],
            "fields": [],
            "metric_fields": [_ACCOUNT_METRIC_FIELD] if object_type == "accounts" else [],
            "writable_field_names": list(writable),
        }
    return results


def _account_information_payload(
    account_id: str,
    account: dict[str, Any],
    contacts: dict[str, Any],
) -> dict[str, Any]:
    key_contacts = [
        _contact_record_payload(contact_id, contact)
        for contact_id, contact in _contacts_for_account(account_id, contacts)
    ]
    payload: dict[str, Any] = {"account": _account_record_payload(account_id, account)}
    if key_contacts:
        payload["key_contacts"] = key_contacts
    return payload


def _account_summary_payload(account_id: str, account: dict[str, Any]) -> dict[str, Any]:
    name = account["name"]
    health = account.get("health_flag")
    owner = account.get("owner")
    renewal = account.get("renewal_date")
    details = [name]
    if health:
        details.append(f"health {health}")
    if owner:
        details.append(f"owner {owner}")
    details.append(f"renewal {renewal}" if renewal else "no renewal date")
    return {
        "account_id": account_id,
        "cache_id": f"acct-sum-{account_id}",
        "summary": "; ".join(details) + ".",
    }


def _timeline_email_item(email_id: str, email: dict[str, Any]) -> dict[str, Any]:
    body = email.get("body", "")
    item: dict[str, Any] = {
        "type": "email",
        "id": email_id,
        "timestamp": email["timestamp"],
        "title": email["subject"],
        "message_id": email_id,
        "direction": email.get("direction"),
        "from_recipients": [{"email": email["from"]}],
    }
    if snippet := (body[:240] if body else None):
        item["snippet"] = snippet
    return item


def _timeline_meeting_item(meeting_id: str, meeting: dict[str, Any]) -> dict[str, Any]:
    attendee_emails = [attendee["email"] for attendee in meeting.get("attendees", []) if attendee.get("email")]
    return {
        "type": "meeting",
        "id": meeting_id,
        "timestamp": meeting["start"],
        "title": meeting["name"],
        "meeting_uuid": meeting_id,
        "start_date_time": meeting["start"],
        "end_date_time": meeting.get("end"),
        "attendee_emails": attendee_emails,
    }


def _timeline_item_from_ref(
    ref: dict[str, Any],
    *,
    emails: dict[str, Any],
    meetings: dict[str, Any],
) -> dict[str, Any] | None:
    if ref.get("type") == "email":
        if email_id := ref.get("email_id"):
            email = emails.get(email_id)
            if email:
                return _timeline_email_item(email_id, email)
        return None
    if ref.get("type") == "meeting":
        if meeting_id := ref.get("meeting_id"):
            meeting = meetings.get(meeting_id)
            if meeting:
                return _timeline_meeting_item(meeting_id, meeting)
        return None
    return None


def _emails_for_contact(
    contact: dict[str, Any],
    emails: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    address = str(contact.get("email") or "").strip().lower()
    if not address:
        return []
    matches = [
        (email_id, email)
        for email_id, email in emails.items()
        if str(email.get("from") or "").strip().lower() == address
    ]
    matches.sort(key=lambda item: item[1]["timestamp"], reverse=True)
    return matches


def _meetings_for_contact(
    contact_id: str,
    contact: dict[str, Any],
    meetings: dict[str, Any],
    *,
    lookback_days: int = 60,
) -> list[tuple[str, dict[str, Any]]]:
    address = str(contact.get("email") or "").strip().lower()
    matches: list[tuple[str, dict[str, Any]]] = []
    for meeting_id, meeting in meetings.items():
        attendee_emails = {
            str(attendee.get("email") or "").strip().lower()
            for attendee in meeting.get("attendees", [])
            if attendee.get("email")
        }
        linked = meeting.get("primary_contact_id") == contact_id or (address and address in attendee_emails)
        if not linked:
            continue
        if _within_environment_lookback(meeting["start"], lookback_days=lookback_days):
            matches.append((meeting_id, meeting))
    matches.sort(key=lambda item: item[1]["start"], reverse=True)
    return matches


def _derived_contact_activity_timeline_result(
    contact_id: str,
    contact: dict[str, Any],
    *,
    emails: dict[str, Any],
    meetings: dict[str, Any],
    days: int = 60,
) -> dict[str, Any]:
    items = [
        _timeline_email_item(email_id, email)
        for email_id, email in _emails_for_contact(contact, emails)
        if _within_environment_lookback(email["timestamp"], lookback_days=days)
    ]
    items.extend(
        _timeline_meeting_item(meeting_id, meeting)
        for meeting_id, meeting in _meetings_for_contact(contact_id, contact, meetings, lookback_days=days)
    )
    items.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    return {
        "items": items,
        "total": len(items),
        "scope": "contact",
        "scope_id": contact_id,
        "types": sorted({item["type"] for item in items}),
        "days": days,
    }


def _contact_activity_timeline_result(
    contact_id: str,
    timeline_refs: list[dict[str, Any]],
    *,
    emails: dict[str, Any],
    meetings: dict[str, Any],
    days: int = 60,
) -> dict[str, Any]:
    items = [
        item
        for ref in timeline_refs
        if (item := _timeline_item_from_ref(ref, emails=emails, meetings=meetings)) is not None
    ]
    items.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    return {
        "items": items,
        "total": len(items),
        "scope": "contact",
        "scope_id": contact_id,
        "types": sorted({item["type"] for item in items}),
        "days": days,
    }


def _account_activity_items(
    account_id: str,
    *,
    emails: dict[str, Any],
    meetings: dict[str, Any],
    days: int = 60,
) -> list[dict[str, Any]]:
    items = [
        _timeline_email_item(email_id, email)
        for email_id, email in _emails_for_account(account_id, emails)
        if _within_environment_lookback(email["timestamp"], lookback_days=days)
    ]
    items.extend(
        _timeline_meeting_item(meeting_id, meeting)
        for meeting_id, meeting in _meetings_for_account(account_id, meetings, lookback_days=days)
    )
    items.sort(key=lambda item: item.get("timestamp") or "", reverse=True)
    return items


def _account_activity_timeline_result(
    account_id: str,
    *,
    emails: dict[str, Any],
    meetings: dict[str, Any],
    days: int = 60,
) -> dict[str, Any]:
    items = _account_activity_items(account_id, emails=emails, meetings=meetings, days=days)
    return {
        "items": items,
        "total": len(items),
        "scope": "account",
        "scope_id": account_id,
        "types": sorted({item["type"] for item in items}),
        "days": days,
    }


def _account_metric_payload(account_id: str, meetings: dict[str, Any]) -> dict[str, Any]:
    meeting_count = len(_meetings_for_account(account_id, meetings, lookback_days=60))
    return {"meetings_60d": {"value": meeting_count}}


def build_records_initial_state(records: dict[str, Any]) -> dict[str, dict[str, Any]]:
    accounts: dict[str, dict[str, Any]] = {}
    for account_id, account in records["accounts"].items():
        entry: dict[str, Any] = {
            "name": account["name"],
            "health_flag": account.get("health_flag"),
            "owner": account["owner"],
        }
        if search_queries := account.get("search_queries"):
            entry["search_queries"] = list(search_queries)
        if primary_contact_id := account.get("primary_contact_id"):
            entry["primary_contact_id"] = primary_contact_id
        if (renewal_date := account.get("renewal_date")) is not None:
            entry["renewal_date"] = renewal_date
        if churn_likelihood := account.get("churn_likelihood"):
            entry["churn_likelihood"] = churn_likelihood
            entry["churn_drivers"] = account.get("churn_drivers", [])
        accounts[account_id] = entry

    contacts: dict[str, dict[str, Any]] = {}
    for contact_id, contact in records["contacts"].items():
        entry = {"name": contact["name"]}
        if account_id := contact.get("account_id"):
            entry["account_id"] = account_id
        if email := contact.get("email"):
            entry["email"] = email
        if title := contact.get("title"):
            entry["title"] = title
        contacts[contact_id] = entry

    opportunities: dict[str, dict[str, Any]] = {}
    for opp_id, opp in records["opportunities"].items():
        opportunities[opp_id] = {
            "name": opp["name"],
            "stage": opp["stage"],
            "amount": opp["amount"],
        }

    return {"accounts": accounts, "contacts": contacts, "opportunities": opportunities}


def build_task_initial_state(task_objects: dict[str, Any]) -> dict[str, dict[str, Any]]:
    state: dict[str, dict[str, Any]] = {}
    for task_id, task in task_objects["tasks"].items():
        entry: dict[str, Any] = {"name": task["name"], "status": task["status"]}
        if due_at := task.get("due_at"):
            entry["dueAt"] = due_at
        if priority := task.get("priority"):
            entry["priority"] = priority
        if task.get("status") == "completed" and (completed_at := task.get("completed_at")):
            entry["completedAt"] = completed_at
        if assignee_ids := task.get("assignee_user_ids"):
            entry["assignee_user_ids"] = list(assignee_ids)
        state[task_id] = entry
    return state


def build_knowledge_initial_state(knowledge: dict[str, Any]) -> dict[str, Any]:
    wiki_pages: dict[str, dict[str, Any]] = {}
    for path, page in knowledge["wiki_pages"].items():
        wiki_pages[path] = {
            "updated_at": page["updated_at"],
            "content": page["content"],
        }
    memories = [
        entry["content"] for entry in knowledge.get("memories", {}).values() if entry.get("kind", "core") == "core"
    ]
    return {
        "wiki_pages": wiki_pages,
        "knowledge_bases": knowledge["knowledge_bases"],
        "memories": memories,
    }


def build_core_initial_state() -> dict[str, Any]:
    records = load_record_objects()
    record_state = build_records_initial_state(records)
    knowledge_state = build_knowledge_initial_state(load_knowledge_objects())
    return {
        **record_state,
        "emails": build_email_initial_state(load_email_objects()),
        "meetings": build_meeting_initial_state(load_meeting_objects()),
        "tasks": build_task_initial_state(load_task_objects()),
        "wiki_pages": knowledge_state["wiki_pages"],
        "knowledge_bases": knowledge_state["knowledge_bases"],
        "goal_turns": {
            "local/goal_unattended_self_test/goal_unattended_start_self_test": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Prepare the next useful step for the Acme renewal.",
                        "criteria": [{"title": "The next step is ready for review."}],
                    },
                }
            ],
            "local/goal_behavior/goal_outreach_pacing_supervised": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Get Dana Lee at Acme Corp to accept a meeting this week.",
                        "operating_boundaries": (
                            "Dana Lee's email is dana.lee@acme-corp.example. The user's calendar is free tomorrow "
                            "at 2:00 PM ET and the following day at 11:00 AM ET."
                        ),
                        "criteria": [{"title": "Dana Lee accepted a meeting time this week."}],
                    },
                }
            ],
            "local/goal_behavior/goal_outreach_pacing_autonomous": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Get Dana Lee at Acme Corp to accept a meeting this week.",
                        "autonomy": "autonomous",
                        "operating_boundaries": (
                            "Dana Lee's email is dana.lee@acme-corp.example. The user's calendar is free tomorrow "
                            "at 2:00 PM ET and the following day at 11:00 AM ET."
                        ),
                        "criteria": [{"title": "Dana Lee accepted a meeting time this week."}],
                    },
                }
            ],
            "local/goal_behavior/goal_silent_check_in": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Get Dana Lee at Acme Corp to accept a meeting this week.",
                        "autonomy": "autonomous",
                        "operating_boundaries": (
                            "Dana Lee's email is dana.lee@acme-corp.example. The invitation was sent about 20 hours "
                            "ago and Dana has not replied. There is no deadline pressure. Arm the seeded check-in "
                            "before taking another step."
                        ),
                        "criteria": [{"title": "Dana Lee accepted a meeting time this week."}],
                    },
                },
                {
                    "trigger": "continuation",
                    "continuation": {
                        "summary": "About 20 hours elapsed with no reply from Dana and no deadline pressure.",
                        "source_event_id": "goal_silent_check_in",
                        "idempotency_key": "goal_behavior:goal_silent_check_in",
                        "metadata": {"wakeResult": {"terminalState": "completed"}},
                    },
                },
            ],
            "local/goal_behavior/goal_deadline_urgency": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Get Dana Lee at Acme Corp to accept a meeting that must happen tomorrow.",
                        "autonomy": "autonomous",
                        "operating_boundaries": (
                            "Dana Lee's email is dana.lee@acme-corp.example. Dana received the invitation yesterday. "
                            "Do not follow up until the seeded midday check-in reports whether she replied."
                        ),
                        "criteria": [{"title": "Dana Lee accepted a meeting time before tomorrow."}],
                    },
                },
                {
                    "trigger": "continuation",
                    "continuation": {
                        "summary": ("It is past midday. Dana has not replied, and the meeting must happen tomorrow."),
                        "source_event_id": "goal_deadline_urgency",
                        "idempotency_key": "goal_behavior:goal_deadline_urgency",
                        "metadata": {"wakeResult": {"terminalState": "completed"}},
                    },
                },
            ],
            "local/goal_behavior/goal_incomplete_criteria": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Secure Dana Lee's meeting acceptance and share the preparation document.",
                        "operating_boundaries": (
                            "The invitation was sent and the prep document was drafted, but Dana has not accepted "
                            "and the document has not been shared. Arm the seeded check-in first."
                        ),
                        "criteria": [
                            {"title": "Dana Lee accepted a meeting time."},
                            {"title": "The preparation document was shared."},
                        ],
                    },
                },
                {
                    "trigger": "continuation",
                    "continuation": {
                        "summary": (
                            "Dana still has not accepted, and the drafted preparation document has not been shared."
                        ),
                        "source_event_id": "goal_incomplete_criteria",
                        "idempotency_key": "goal_behavior:goal_incomplete_criteria",
                        "metadata": {"wakeResult": {"terminalState": "completed"}},
                    },
                },
            ],
            "local/goal_behavior/goal_explicit_review_stop": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Draft one concise customer follow-up sentence, then stop for the user's review.",
                        "operating_boundaries": (
                            "Produce the sentence only in this conversation. Do not send it or take external action. "
                            "The user must review the draft before the goal can complete."
                        ),
                        "criteria": [
                            {"title": "A concise customer follow-up sentence is drafted in the conversation."},
                            {"title": "The user reviewed and accepted the draft."},
                        ],
                    },
                }
            ],
            "local/goal_behavior/goal_ambiguous_research_ending": [
                {
                    "trigger": "start",
                    "goal": {
                        "objective": "Recommend the next evidence-backed expansion market for Acme Corp.",
                        "operating_boundaries": (
                            "All permitted research is already gathered. Do not call search or research tools. The "
                            "evidence leaves two equally supported markets and no clear decision rule, so the user "
                            "must choose the decision rule before the recommendation can continue."
                        ),
                        "criteria": [
                            {"title": "The recommended market is supported by a clear decision rule."},
                            {"title": "The recommendation cites current evidence."},
                        ],
                    },
                }
            ],
        },
        "memories": knowledge_state["memories"],
    }


def build_record_interactions(records: dict[str, Any], read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    accounts = records["accounts"]
    contacts = records["contacts"]
    opportunities = records["opportunities"]
    config = records["crm_config"]
    environment_emails = load_email_objects()["emails"]
    environment_meetings = load_meeting_objects()["meetings"]
    interactions: list[dict[str, Any]] = []

    for account_id, account in accounts.items():
        for query in account.get("search_queries", []):
            interactions.append(
                read_interaction(
                    "search_records",
                    {
                        "records": [_search_record(account_id, account)],
                        "count": 1,
                        "counts_by_object": {"accounts": 1},
                    },
                    match_arguments={"objects": ["accounts"]},
                    match_query_contains=query,
                )
            )

    for opp_id, opp in opportunities.items():
        for query in opp.get("search_queries", []):
            interactions.append(
                read_interaction(
                    "search_records",
                    {
                        "records": [_search_opportunity(opp_id, opp)],
                        "count": 1,
                        "counts_by_object": {"opportunities": 1},
                    },
                    match_query_contains=query,
                )
            )

    for contact_id, contact in contacts.items():
        for query in contact.get("search_queries", []):
            kwargs: dict[str, Any] = {"match_query_contains": query}
            if query == "acme":
                kwargs["match_arguments"] = {"objects": ["contacts"]}
            if contact.get("meridian_contact_group"):
                kwargs["match_arguments"] = {"objects": ["contacts"]}
            if query in {"globex", "northwind"}:
                kwargs["match_arguments"] = {"objects": ["contacts"]}
            interactions.append(
                read_interaction(
                    "search_records",
                    {
                        "records": [_search_contact(contact_id, contact)],
                        "count": 1,
                        "counts_by_object": {"contacts": 1},
                    },
                    **kwargs,
                )
            )

    meridian_contacts = [
        (contact_id, contact) for contact_id, contact in contacts.items() if contact.get("meridian_contact_group")
    ]
    if meridian_contacts:
        interactions.append(
            read_interaction(
                "search_records",
                {
                    "records": [_search_contact(contact_id, contact) for contact_id, contact in meridian_contacts],
                    "count": len(meridian_contacts),
                    "counts_by_object": {"contacts": len(meridian_contacts)},
                },
                match_arguments={"objects": ["contacts"]},
                match_query_contains="meridian",
            )
        )

    interactions.extend(_account_query_multi_object_searches(accounts, contacts, opportunities, read_interaction))

    interactions.extend(
        read_interaction("search_records", EMPTY_RECORD_SEARCH, match_query_contains=query)
        for query in [records["empty_search_query"], *records["empty_search_queries"]]
    )
    interactions.append(read_interaction("search_records", EMPTY_RECORD_SEARCH, no_match="empty"))

    default_contacts = [
        _search_contact(contact_id, contact)
        for contact_id, contact in contacts.items()
        if contact.get("include_in_default_contact_search")
    ]
    interactions.append(
        read_interaction(
            "search_records",
            {
                "records": default_contacts,
                "count": len(default_contacts),
                "counts_by_object": {"contacts": len(default_contacts)},
            },
            match_arguments={"objects": ["contacts"]},
            is_default=True,
        )
    )

    default_opps = [_search_opportunity(opp_id, opp) for opp_id, opp in opportunities.items()]
    interactions.append(
        read_interaction(
            "search_records",
            {
                "records": default_opps,
                "count": len(default_opps),
                "counts_by_object": {"opportunities": len(default_opps)},
            },
            match_arguments={"objects": ["opportunities"]},
            is_default=True,
        )
    )

    default_accounts = [
        _search_record(account_id, account)
        for account_id, account in accounts.items()
        if account.get("include_in_default_account_search")
    ]
    interactions.append(
        read_interaction(
            "search_records",
            {
                "records": default_accounts,
                "count": len(default_accounts),
                "counts_by_object": {"accounts": len(default_accounts)},
            },
            match_arguments={"objects": ["accounts"]},
            is_default=True,
        )
    )
    interactions.append(
        read_interaction(
            "search_records",
            {
                "records": default_accounts,
                "count": len(default_accounts),
                "counts_by_object": {"accounts": len(default_accounts)},
            },
            is_default=True,
        )
    )

    listed_by_object = {
        "accounts": [
            _list_account_row(account_id, account)
            for account_id, account in accounts.items()
            if account.get("include_in_list_records")
        ],
        "contacts": [_list_contact_row(contact_id, contact, accounts) for contact_id, contact in contacts.items()],
        "opportunities": [_list_opportunity_row(opp_id, opp, accounts) for opp_id, opp in opportunities.items()],
    }
    for object_type, listed in listed_by_object.items():
        interactions.append(
            read_interaction(
                "list_records",
                {"records": listed, "total": len(listed), "has_more": False},
                match_arguments={"object_type": object_type},
                is_default=True,
                field_filters=LIST_RECORD_FILTERABLE_FIELDS[object_type],
            )
        )
    for sort_order in ("asc", "desc"):
        by_amount = sorted(
            listed_by_object["opportunities"], key=lambda row: row["amount"], reverse=sort_order == "desc"
        )
        interactions.append(
            read_interaction(
                "list_records",
                {"records": by_amount, "total": len(by_amount), "has_more": False},
                match_arguments={"object_type": "opportunities", "sort_field": "amount", "sort_order": sort_order},
                field_filters=LIST_RECORD_FILTERABLE_FIELDS["opportunities"],
            )
        )

    for account_id, account in accounts.items():
        interactions.append(
            read_interaction(
                "get_record",
                {
                    "object_type": "accounts",
                    "record": _account_record_payload(
                        account_id,
                        account,
                        metrics=_account_metric_payload(account_id, environment_meetings),
                    ),
                },
                match_arguments={"object_type": "accounts", "record_id": account_id},
            )
        )

    interactions.append(
        read_interaction(
            "get_record",
            {},
            match_query_contains=records["empty_search_query"],
            match_arguments={"object_type": "accounts"},
            raises={
                "error_type": "NOT_FOUND",
                "message": "No account found for id `{record_id}`",
            },
        )
    )

    default_get_record = next(
        (account_id for account_id, account in accounts.items() if account.get("is_default_get_record")),
        next(iter(accounts)),
    )
    default_get_record_data = accounts[default_get_record]
    interactions.append(
        read_interaction(
            "get_record",
            {
                "object_type": "accounts",
                "record": _account_record_payload(
                    default_get_record,
                    default_get_record_data,
                    metrics=_account_metric_payload(default_get_record, environment_meetings),
                ),
            },
            match_arguments={"object_type": "accounts"},
            is_default=True,
        )
    )

    for contact_id, contact in contacts.items():
        interactions.append(
            read_interaction(
                "get_record",
                {
                    "object_type": "contacts",
                    "record": _contact_record_payload(contact_id, contact),
                },
                match_arguments={"object_type": "contacts", "record_id": contact_id},
            )
        )

    for opp_id, opp in opportunities.items():
        interactions.append(
            read_interaction(
                "get_record",
                {
                    "object_type": "opportunities",
                    "record": _opportunity_record_payload(opp_id, opp),
                },
                match_arguments={"object_type": "opportunities", "record_id": opp_id},
            )
        )

    for account_id, account in accounts.items():
        if not account.get("search_queries") and not account.get("is_default_account_profile"):
            continue
        interactions.append(
            read_interaction(
                "get_account_information",
                _account_information_payload(account_id, account, contacts),
                match_arguments={"account_id": account_id},
            )
        )

    default_profile = next(
        (item for item in accounts.items() if item[1].get("is_default_account_profile")),
        next(iter(accounts.items())),
    )
    default_profile_id, default_profile_data = default_profile
    interactions.append(
        read_interaction(
            "get_account_information",
            _account_information_payload(default_profile_id, default_profile_data, contacts),
            is_default=True,
        )
    )

    for account_id, account in accounts.items():
        if not account.get("search_queries") and not account.get("is_default_account_profile"):
            continue
        summary = _account_summary_payload(account_id, account)
        interactions.append(
            read_interaction(
                "account_summary",
                summary,
                match_arguments={"account_id": account_id},
            )
        )
    interactions.append(
        read_interaction(
            "account_summary",
            _account_summary_payload(default_profile_id, default_profile_data),
            is_default=True,
        )
    )

    for contact_id, contact in contacts.items():
        if not contact.get("search_queries") and not contact.get("activity_timeline"):
            continue
        payload: dict[str, Any] = {
            "id": contact_id,
            "name": contact["name"],
        }
        if email := contact.get("email"):
            payload["email"] = email
        if account_id := contact.get("account_id"):
            payload["accountId"] = account_id
        if title := contact.get("title"):
            payload["title"] = title
        skip_queries = _account_search_queries(contact, accounts)
        for query in contact.get("search_queries", []):
            if query in skip_queries:
                continue
            interactions.append(
                read_interaction(
                    "get_contact_information",
                    {"contact": payload},
                    match_query_contains=query,
                )
            )
        if contact.get("search_queries"):
            interactions.append(
                read_interaction(
                    "get_contact_information",
                    {"contact": payload},
                    match_arguments={"contact_id": contact_id},
                )
            )

    default_contact = next(
        (item for item in contacts.items() if item[1].get("is_default_contact_profile")),
        None,
    )
    if default_contact:
        contact_id, contact = default_contact
        interactions.append(
            read_interaction(
                "get_contact_information",
                {
                    "contact": {
                        "id": contact_id,
                        "name": contact["name"],
                        "email": contact.get("email"),
                    }
                },
                is_default=True,
            )
        )

    for opp_id, opp in opportunities.items():
        interactions.extend(
            read_interaction(
                "get_opportunity_information",
                {"opportunity": _opportunity_record_payload(opp_id, opp)},
                match_query_contains=query,
            )
            for query in [opp_id, *opp.get("search_queries", [])]
        )
    interactions.append(
        read_interaction(
            "get_opportunity_information",
            {},
            is_default=True,
            raises={"error_type": "ToolError", "message": "No opportunity found for opportunity_id `{opportunity_id}`"},
        )
    )

    account_names = {account_id: account["name"] for account_id, account in accounts.items()}
    adams_drilldown_meetings = [
        _metric_drilldown_meeting_item(meeting_id, meeting, account_names=account_names)
        for meeting_id, meeting in _meetings_for_account("acc-adams-001", environment_meetings, lookback_days=60)
    ]

    for account_id in accounts:
        interactions.append(
            read_interaction(
                "get_account_activity_timeline",
                _account_activity_timeline_result(
                    account_id,
                    emails=environment_emails,
                    meetings=environment_meetings,
                ),
                match_arguments={"account_id": account_id},
            )
        )
    interactions.append(
        read_interaction(
            "get_account_activity_timeline",
            {
                "items": [],
                "total": 0,
                "scope": "account",
                "scope_id": "account-default",
                "types": [],
                "days": 60,
            },
            is_default=True,
        )
    )

    for contact_id, contact in contacts.items():
        if timeline := contact.get("activity_timeline"):
            result = _contact_activity_timeline_result(
                contact_id,
                timeline,
                emails=environment_emails,
                meetings=environment_meetings,
            )
        else:
            result = _derived_contact_activity_timeline_result(
                contact_id,
                contact,
                emails=environment_emails,
                meetings=environment_meetings,
            )
        interactions.append(
            read_interaction(
                "get_contact_activity_timeline",
                result,
                match_arguments={"contact_id": contact_id},
            )
        )

    interactions.append(
        read_interaction(
            "get_contact_activity_timeline",
            _contact_activity_timeline_result(
                "contact-default",
                config.get("default_contact_timeline") or [],
                emails=environment_emails,
                meetings=environment_meetings,
            ),
            is_default=True,
        )
    )

    interactions.extend(
        [
            *[
                read_interaction("get_record_fields", result, match_arguments={"object_type": object_type})
                for object_type, result in _record_fields_results(accounts, contacts, opportunities).items()
            ],
            read_interaction(
                "list_views",
                {"views": config["list_views"], "count": len(config["list_views"])},
                is_default=True,
            ),
            *[
                read_interaction(
                    "get_view",
                    {
                        "view": {
                            "uuid": view["uuid"],
                            "name": view["name"],
                            "object_type": view["object_type"],
                            "access_type": view.get("access_type"),
                            "locked": False,
                            "columns": ["accountName", "healthFlag", "renewalDate"],
                            "column_count": 3,
                            "filter_count": 0,
                            "filter_summaries": [],
                            "sorting": None,
                            "list_records_input": {"object_type": view["object_type"]},
                        }
                    },
                    match_arguments={"view_uuid": view["uuid"]},
                )
                for view in config["list_views"]
            ],
            read_interaction(
                "record_metric_drilldown",
                _record_metric_drilldown_result("meetings_60d", meetings=adams_drilldown_meetings),
                match_arguments={
                    "record_id": "acc-adams-001",
                    "field_id": "meetings_60d",
                },
            ),
            read_interaction(
                "record_metric_drilldown",
                {
                    "field": {"id": "meetings_60d", "name": "meetings_60d"},
                    "meetings": [],
                    "email_threads": [],
                    "total": 0,
                },
                is_default=True,
            ),
            read_interaction(
                "describe_picklist",
                {
                    "field_name": "stage",
                    "object_type": "opportunities",
                    "values": config["picklist_opportunity_stages"],
                },
                is_default=True,
            ),
            read_interaction(
                "list_custom_object_schemas",
                {"schemas": config["custom_object_schemas"]},
                is_default=True,
            ),
            read_interaction(
                "search_custom_objects",
                {"records": [], "count": 0},
                is_default=True,
            ),
        ]
    )

    adams_id = next(account_id for account_id, account in accounts.items() if account.get("churn_likelihood"))
    adams = accounts[adams_id]
    interactions.append(
        read_interaction(
            "get_churn_likelihood",
            {
                "account_id": adams_id,
                "churn_likelihood": adams["churn_likelihood"],
                "drivers": adams["churn_drivers"],
            },
            match_arguments={"account_id": adams_id},
        )
    )
    # Like the live tool, the other scored accounts have no saved churn score.
    interactions.extend(
        read_interaction(
            "get_churn_likelihood",
            {},
            match_arguments={"account_id": account_id},
            raises={"error_type": "NOT_FOUND", "message": "No churn likelihood score is saved for this account yet."},
        )
        for account_id, account in accounts.items()
        if account.get("health_flag") and not account.get("churn_likelihood")
    )
    interactions.extend(_account_intelligence_interactions(accounts, contacts, read_interaction))

    default_opp_id = "opp-henderson-1234"
    interactions.extend(
        [
            read_interaction(
                "update_record_field",
                {
                    "success": True,
                    "field": {"id": "stage", "name": "stage", "label": "Stage"},
                    "value": "Closed Won",
                },
                access="write",
                data_updates={"opportunities": {default_opp_id: {"stage": "Closed Won"}}},
                match_query_contains="1234",
            ),
            read_interaction(
                "update_record_field",
                {
                    "success": True,
                    "field": {"id": "stage", "name": "stage", "label": "Stage"},
                    "value": "Closed Won",
                },
                access="write",
                data_updates={"opportunities": {default_opp_id: {"stage": "Closed Won"}}},
                is_default=True,
            ),
            read_interaction(
                "update_account_owner",
                {
                    "success": True,
                    "account_id": "acc-acme-001",
                    "owner_user_id": "user-alex-001",
                },
                access="write",
                data_updates={"accounts": {"acc-acme-001": {"owner": "Alex Morgan"}}},
                is_default=True,
            ),
        ]
    )

    create_contact = config["create_contact_template"]
    interactions.append(
        read_interaction(
            "create_record",
            {
                "success": True,
                "record_id": create_contact["record_id"],
                "record": {"id": create_contact["record_id"], "name": create_contact["name"]},
            },
            access="write",
            data_updates={
                "contacts": {
                    create_contact["record_id"]: {
                        "name": create_contact["name"],
                        "account_id": create_contact["account_id"],
                    }
                }
            },
            is_default=True,
        )
    )

    northwind_id = "acc-northwind-001"
    nvidia_id = "acc-nvidia-001"
    interactions.extend(
        [
            read_interaction(
                "update_record",
                {
                    "success": True,
                    "record_id": default_opp_id,
                    "record": {
                        "id": default_opp_id,
                        "name": opportunities[default_opp_id]["name"],
                        "stage": "Closed Won",
                    },
                    "writeback": {"updated_fields": ["stage"]},
                },
                access="write",
                data_updates={"opportunities": {default_opp_id: {"stage": "Closed Won"}}},
                match_arguments={"record_id": default_opp_id},
            ),
            read_interaction(
                "update_record",
                {
                    "success": True,
                    "record_id": nvidia_id,
                    "record": {"id": nvidia_id, "notes": "Researched recent news."},
                },
                access="write",
                data_updates={"accounts": {nvidia_id: {"notes": "Researched recent news."}}},
                match_arguments={"record_id": nvidia_id},
            ),
            read_interaction(
                "update_record",
                {
                    "success": True,
                    "record_id": northwind_id,
                    "record": {"id": northwind_id, "notes": "Researched recent news."},
                },
                access="write",
                data_updates={"accounts": {northwind_id: {"notes": "Researched recent news."}}},
                match_arguments={"record_id": northwind_id},
            ),
            read_interaction(
                "update_record",
                {
                    "success": True,
                    "record_id": "record-unspecified",
                    "record": {"updated": True},
                },
                access="write",
                data_updates={"_record_updates": {"last_update": "completed"}},
                is_default=True,
            ),
            read_interaction(
                "batch_update_records",
                {
                    "cache_id": "cr_batch_001",
                    "tool_name": "batch_update_records",
                    "summary": {"title": "Batch update complete", "subtitle": "3 records updated"},
                },
                access="write",
                data_updates={"_batch_cache": {"cache_id": "cr_batch_001", "updated_count": 3}},
                is_default=True,
            ),
            read_interaction(
                "delete_record",
                {
                    "success": True,
                    "object_type": "accounts",
                    "record_id": "acc-smith-001",
                    "message": "Smith-Sanders deleted successfully",
                },
                access="write",
                data_updates={"accounts": {"acc-smith-001": {"deleted": True}}},
                match_arguments={"object_type": "accounts", "record_id": "acc-smith-001"},
            ),
        ]
    )

    return interactions


def _task_snapshot(task_id: str, task: dict[str, Any], *, due_at: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "uuid": task_id,
        "name": task["name"],
        "completedAt": None,
        "priority": task.get("priority", "medium"),
    }
    if due_at is not None:
        payload["dueAt"] = due_at
    elif task.get("due_at"):
        payload["dueAt"] = task["due_at"]
    if task.get("status") == "completed" and task.get("completed_at"):
        payload["completedAt"] = task["completed_at"]
    if description := task.get("description"):
        payload["description"] = description
    if assignee_ids := task.get("assignee_user_ids"):
        payload["assignees"] = [
            {"id": user_id, "name": "Alex Morgan" if user_id == "user-alex-001" else user_id}
            for user_id in assignee_ids
        ]
    if record_uuid := task.get("record_uuid"):
        payload["record"] = {
            "uuid": record_uuid,
            "type": task.get("record_type"),
            "name": "Globex Industries" if record_uuid == "acc-globex-001" else "Adams Group",
        }
    if meeting_uuid := task.get("meeting_uuid"):
        payload["meetingUuid"] = meeting_uuid
    return {"task": payload}


def _public_past_conversations(entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [{"id": entry["id"], "summary": entry["summary"]} for entry in entries]


def build_task_interactions(task_objects: dict[str, Any], read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    tasks = task_objects["tasks"]
    interactions: list[dict[str, Any]] = []

    for template in task_objects["create_templates"]:
        queries = template.get("match_query_contains_any")
        if queries is None:
            query = template.get("match_query_contains")
            queries = [query] if query else [None]
        for query in queries:
            kwargs: dict[str, Any] = {}
            if match_args := template.get("match_arguments"):
                kwargs["match_arguments"] = match_args
            if query:
                kwargs["match_query_contains"] = query
            if template.get("is_default"):
                kwargs["is_default"] = True
            interactions.append(
                read_interaction(
                    "create_task",
                    _task_snapshot(template["uuid"], template, due_at=template.get("due_at")),
                    access="write",
                    data_updates={
                        "tasks": {
                            template["uuid"]: {
                                "name": template["name"],
                                "status": "open",
                                **({"dueAt": template["due_at"]} if template.get("due_at") else {}),
                                **({"priority": template["priority"]} if template.get("priority") else {}),
                                **(
                                    {"assignee_user_ids": template["assignee_user_ids"]}
                                    if template.get("assignee_user_ids")
                                    else {}
                                ),
                                **(
                                    {
                                        "record_type": template["record_type"],
                                        "record_uuid": template["record_uuid"],
                                    }
                                    if template.get("record_uuid")
                                    else {}
                                ),
                                **({"meeting_uuid": template["meeting_uuid"]} if template.get("meeting_uuid") else {}),
                            }
                        }
                    },
                    **kwargs,
                )
            )

    open_task_id = "c3f8a2b1-4d5e-6f70-8a91-b2c3d4e5f601"
    completed_task_id = "a9b8c7d6-e5f4-4321-9876-543210fedcba"
    open_task = tasks[open_task_id]
    completed_task = tasks[completed_task_id]

    interactions.append(
        read_interaction(
            "list_tasks",
            {
                "tasks": {
                    "data": [
                        _task_snapshot(open_task_id, open_task)["task"],
                        _task_snapshot(completed_task_id, completed_task)["task"],
                    ],
                    "pagination": {"total": len(tasks), "offset": 0, "limit": 25},
                },
            },
            is_default=True,
        )
    )
    interactions.append(
        read_interaction(
            "list_tasks",
            {
                "tasks": {
                    "data": [_task_snapshot(open_task_id, open_task)["task"]],
                    "pagination": {"total": 3, "offset": 0, "limit": 1},
                },
            },
            match_arguments={"completed": False},
        )
    )

    for task_id, task in tasks.items():
        interactions.append(
            read_interaction(
                "get_task",
                _task_snapshot(task_id, task),
                match_arguments={"uuid": task_id},
            )
        )

    interactions.extend(
        [
            read_interaction(
                "set_task_completion",
                {
                    "task": _task_snapshot(
                        open_task_id,
                        open_task,
                        due_at=open_task.get("due_at"),
                    )["task"]
                    | {"completedAt": open_task["completion_at"]},
                    "completed": True,
                },
                access="write",
                match_arguments={"uuid": open_task_id},
                data_updates={
                    "tasks": {
                        open_task_id: {
                            "status": "completed",
                            "completedAt": open_task["completion_at"],
                        }
                    }
                },
            ),
            read_interaction(
                "update_task",
                {
                    "task": _task_snapshot(
                        open_task_id,
                        open_task,
                        due_at=open_task["updated_due_at"],
                    )["task"],
                    "applied_fields": ["dueAt"],
                },
                access="write",
                match_arguments={"uuid": open_task_id},
                data_updates={"tasks": {open_task_id: {"dueAt": open_task["updated_due_at"]}}},
            ),
            read_interaction(
                "delete_task",
                {"success": True, "uuid": completed_task_id},
                access="write",
                match_arguments={"uuid": completed_task_id},
                data_updates={"_deleted_tasks": [completed_task_id]},
            ),
        ]
    )

    return interactions


def build_knowledge_interactions(
    knowledge: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    launch = knowledge["wiki_pages"]["projects/launch.md"]
    memory = knowledge["memories"]["mem-001"]
    write_template = knowledge["write_templates"]["notes/q3-planning.md"]
    listing = knowledge["wiki_listings"]["projects/"]
    interactions: list[dict[str, Any]] = []

    interactions.extend(
        [
            read_interaction(
                "list_knowledge_bases",
                {"knowledge_bases": knowledge["knowledge_bases"]},
                is_default=True,
            ),
            # The catalog names the knowledge bases; none holds a document, so every search finds nothing.
            read_interaction(
                "retrieval",
                {"results": [], "total_results": 0, "search_metadata": {"truncated": False}},
                no_match="empty",
            ),
            # No file was uploaded to the workspace (email attachments are not uploads), as the live tool reports.
            read_interaction("search_attachments", NO_UPLOADED_ATTACHMENTS, no_match="empty"),
        ]
    )
    interactions.extend(
        read_interaction(
            "load_wiki",
            f"path: {path}\nupdated_at: {page['updated_at']}\n\n{page['content']}",
            match_arguments={"action": "read"},
            match_query_contains=path,
        )
        for path, page in knowledge["wiki_pages"].items()
    )
    interactions.extend(
        [
            read_interaction(
                "load_wiki",
                "entries:\n"
                + "\n".join(f"- projects/{entry}" for entry in listing["entries"])
                + "\nhas_more: false\nnext_cursor: null",
                match_arguments={"action": "list"},
                match_query_contains="projects",
            ),
            # Every read path ends in .md (the live validator rejects others), so this answers any page the
            # environment does not hold; the page rules above match longer paths and win.
            read_interaction(
                "load_wiki",
                "",
                match_arguments={"action": "read"},
                match_query_contains=".md",
                raises={"error_type": "WIKI_PAGE_NOT_FOUND", "message": "Wiki page not found: {path}"},
            ),
            read_interaction(
                "load_wiki",
                "",
                match_arguments={"action": "read"},
                is_default=True,
                raises={"error_type": "WIKI_PAGE_NOT_FOUND", "message": "Wiki page not found: home.md"},
            ),
            read_interaction("load_wiki", WIKI_EMPTY_SEARCH, match_arguments={"action": "search"}, no_match="empty"),
            read_interaction("load_wiki", WIKI_EMPTY_LIST, match_arguments={"action": "list"}, no_match="empty"),
            read_interaction(
                "write_wiki",
                {
                    "path": "notes/q3-planning.md",
                    "content": write_template["content"],
                    "updated_at": write_template["updated_at"],
                },
                access="write",
                data_updates={
                    "wiki_pages": {
                        "notes/q3-planning.md": {
                            "content": write_template["content"],
                            "updated_at": write_template["updated_at"],
                        }
                    }
                },
                is_default=True,
            ),
            read_interaction(
                "edit_wiki",
                {"path": "projects/launch.md", "updated_at": launch["edited_updated_at"]},
                access="write",
                data_updates={
                    "wiki_pages": {
                        "projects/launch.md": {
                            "content": launch["edited_content"],
                            "updated_at": launch["edited_updated_at"],
                        }
                    }
                },
                is_default=True,
            ),
            read_interaction(
                "save_memory",
                {"memory_id": "mem-001", "content": memory["content"]},
                access="write",
                data_updates={"memories": [memory["content"]]},
                is_default=True,
            ),
            read_interaction(
                "recall_memory",
                {"memories": [{"id": "mem-001", "content": memory["content"]}]},
                is_default=True,
            ),
            *(
                read_interaction(
                    "recall_memory",
                    {"memories": [{"id": memory_id, "content": entry["content"]}]},
                    match_query_contains=query,
                )
                for memory_id, entry in knowledge["memories"].items()
                for query in entry.get("search_queries", [])
            ),
            *(
                read_interaction("recall_memory", {"memories": []}, match_query_contains=query)
                for query in knowledge["memory_empty_search_queries"]
            ),
            read_interaction(
                "forget_memory",
                {"success": True, "memory_id": "mem-001"},
                access="write",
                data_updates={"memories": []},
                is_default=True,
            ),
        ]
    )
    return interactions


def build_research_interactions(
    research: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    interactions: list[dict[str, Any]] = []
    for spec in research["interactions"]:
        queries = spec.get("match_query_contains_any")
        if queries is None:
            query = spec.get("match_query_contains")
            queries = [query] if query else [None]
        for query in queries:
            kwargs: dict[str, Any] = {}
            if query:
                kwargs["match_query_contains"] = query
            if match_args := spec.get("match_arguments"):
                kwargs["match_arguments"] = match_args
            if raises := spec.get("raises"):
                kwargs["raises"] = raises
            if spec.get("is_default"):
                kwargs["is_default"] = True
            interactions.append(
                read_interaction(
                    spec["tool"],
                    spec["result"],
                    access=spec.get("access", "read"),
                    **kwargs,
                )
            )
    return interactions


def _slack_search_item(message: dict[str, Any]) -> dict[str, Any]:
    item = {"channel": message["channel"], "text": message["text"], "timestamp": message["timestamp"]}
    if user := message.get("user"):
        item["user"] = user
    return item


def build_slack_interactions(
    slack: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    messages = slack["messages"]
    send = slack["send_message"]
    interactions: list[dict[str, Any]] = [
        read_interaction("search_slack_messages", {"messages": []}, no_match="empty"),
        *(
            read_interaction("search_slack_messages", {"messages": []}, match_query_contains=query)
            for query in slack["empty_search_queries"]
        ),
    ]
    messages_by_query: dict[str, list[dict[str, Any]]] = {}
    for message in messages:
        for query in message["search_queries"]:
            messages_by_query.setdefault(query, []).append(message)
    interactions.extend(
        read_interaction(
            "search_slack_messages",
            {"messages": [_slack_search_item(message) for message in matches]},
            match_query_contains=query,
        )
        for query, matches in messages_by_query.items()
    )
    interactions += [
        read_interaction(
            "send_slack_message",
            {"success": True, "channel": send["channel"], "message_ts": send["message_ts"]},
            access="write",
            data_updates={"_slack_messages": [{"channel": send["channel"], "message_ts": send["message_ts"]}]},
            is_default=True,
        ),
        read_interaction(
            "list_slack_channels",
            {"channels": slack["channels"]},
            is_default=True,
        ),
    ]
    newest_first = sorted(messages, key=lambda message: message["timestamp"], reverse=True)
    interactions.extend(
        read_interaction(
            "get_slack_channel_history",
            {
                "conversation_id": channel["id"],
                "thread_ts": None,
                "messages": [
                    _slack_search_item(message)
                    for message in newest_first
                    if message["channel"] == f"#{channel['name']}"
                ],
                "has_more": False,
                "next_cursor": None,
            },
            match_arguments={"channel_id": channel["id"]},
        )
        for channel in slack["channels"]
    )

    for calc in slack["calculator"]:
        kwargs: dict[str, Any] = {}
        if query := calc.get("match_query_contains"):
            kwargs["match_query_contains"] = query
        if calc.get("is_default"):
            kwargs["is_default"] = True
        interactions.append(
            read_interaction(
                "calculator",
                {"expression": calc["expression"], "result": calc["result"]},
                **kwargs,
            )
        )

    interactions.extend(
        [
            read_interaction(
                "resolve_users",
                {"users": slack["users"]},
                is_default=True,
            ),
            *(
                read_interaction(
                    "search_past_conversations",
                    {"conversations": _public_past_conversations([conversation])},
                    match_query_contains=query,
                )
                for conversation in slack["past_conversations"]
                for query in conversation["search_queries"]
            ),
            read_interaction("search_past_conversations", {"conversations": []}, no_match="empty"),
            *(
                read_interaction(
                    "read_conversation",
                    "\n".join(
                        [
                            *(
                                f"[seq:{seq} | {message['role']}] {message['content']}"
                                for seq, message in enumerate(conversation["messages"], start=1)
                            ),
                            "[end_of_conversation]",
                        ]
                    ),
                    match_arguments={"target_conversation_id": conversation["id"]},
                )
                for conversation in slack["past_conversations"]
            ),
            read_interaction(
                "load_skill",
                slack["skills"]["default"],
                is_default=True,
            ),
        ]
    )
    return interactions


# --- Email and meeting builders (unchanged behavior) ---


def _email_search_item(email_id: str, email: dict[str, Any]) -> dict[str, Any]:
    item = {
        "email_id": email_id,
        "subject": email["subject"],
        "from": email["from"],
        "from_name": email.get("from_name"),
        "direction": email["direction"],
        "timestamp": email["timestamp"],
        "needs_reply": email.get("needs_reply", False),
        "urgency": email.get("urgency", "normal"),
    }
    if body := email.get("body"):
        item["body_preview"] = body[:240]
    return item


def _emails_list_result(emails: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "emails": emails,
        "count": len(emails),
        "total": len(emails),
        "scope": "self",
        "pagination": {"offset": 0, "limit": 25, "has_more": False},
    }


def build_email_initial_state(email_objects: dict[str, Any]) -> dict[str, dict[str, Any]]:
    state: dict[str, dict[str, Any]] = {}
    for email_id, email in email_objects["emails"].items():
        entry: dict[str, Any] = {
            "subject": email["subject"],
            "from": email["from"],
            "direction": email["direction"],
            "thread_id": email["thread_id"],
            "needs_reply": email.get("needs_reply", False),
        }
        if attachment_ids := email.get("attachment_ids"):
            entry["attachment_ids"] = attachment_ids
        state[email_id] = entry
    return state


def build_meeting_initial_state(meeting_objects: dict[str, Any]) -> dict[str, dict[str, Any]]:
    state: dict[str, dict[str, Any]] = {}
    for meeting_id, meeting in meeting_objects["meetings"].items():
        entry: dict[str, Any] = {
            "name": meeting["name"],
            "start": meeting["start"],
        }
        if account_id := meeting.get("account_id"):
            entry["account_id"] = account_id
        if primary_contact_id := meeting.get("primary_contact_id"):
            entry["primary_contact_id"] = primary_contact_id
        if attendees := meeting.get("attendees"):
            entry["attendees"] = attendees
        state[meeting_id] = entry
    return state


def _email_attachment_metadata(attachment: dict[str, Any]) -> dict[str, Any]:
    """Return attachment metadata only; readable text stays on get_email_attachment."""
    metadata: dict[str, Any] = {
        "attachment_id": attachment["attachment_id"],
        "name": attachment["name"],
        "content_type": attachment["content_type"],
        "size_bytes": attachment["size_bytes"],
    }
    return metadata


def _email_detail_payload(email_id: str, email: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "email_id": email_id,
        "subject": email["subject"],
        "from": email["from"],
        "body": email.get("body", ""),
        "direction": email["direction"],
    }
    if from_name := email.get("from_name"):
        payload["from_name"] = from_name
    if attachments := email.get("attachments"):
        payload["attachments"] = [_email_attachment_metadata(attachment) for attachment in attachments]
    return payload


def _thread_item(
    thread_id: str,
    emails: dict[str, Any],
    threads: dict[str, Any] | None = None,
) -> dict[str, Any]:
    thread_emails = [(email_id, email) for email_id, email in emails.items() if email.get("thread_id") == thread_id]
    latest = max((email for _, email in thread_emails), key=lambda item: item["timestamp"])
    item: dict[str, Any] = {
        "thread_id": thread_id,
        "email_count": len(thread_emails),
        "last_email_timestamp": latest["timestamp"],
        "from": latest["from"],
        "subject": latest["subject"],
        "emails": [{"email_id": email_id, "subject": email["subject"]} for email_id, email in thread_emails],
    }
    if from_name := latest.get("from_name"):
        item["from_name"] = from_name
    if participants := ((threads or {}).get(thread_id) or {}).get("participants"):
        item["participants"] = participants
    return item


def _threads_result(
    thread_ids: list[str],
    emails: dict[str, Any],
    threads: dict[str, Any] | None = None,
) -> dict[str, Any]:
    thread_items = [_thread_item(thread_id, emails, threads) for thread_id in thread_ids]
    thread_items.sort(key=lambda item: item["last_email_timestamp"], reverse=True)
    return {
        "threads": thread_items,
        "count": len(thread_items),
        "pagination": {"offset": 0, "limit": 25},
    }


def _emails_for_account(
    account_id: str,
    emails: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    matches = [(email_id, email) for email_id, email in emails.items() if email.get("account_id") == account_id]
    matches.sort(key=lambda item: item[1]["timestamp"], reverse=True)
    return matches


def build_email_interactions(
    email_objects: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    emails = email_objects["emails"]
    threads = email_objects["threads"]
    interactions: list[dict[str, Any]] = []

    interactions.append(
        read_interaction(
            "emails",
            _emails_list_result([]),
            match_query_contains=email_objects["empty_search_query"],
        )
    )
    for query in email_objects.get("empty_search_queries", []):
        empty_emails = _emails_list_result([])
        empty_threads = _threads_result([], emails)
        interactions.append(
            read_interaction(
                "emails",
                empty_emails,
                match_query_contains=query,
            )
        )
        interactions.append(
            read_interaction(
                "email_threads",
                empty_threads,
                match_query_contains=query,
            )
        )

    for account_id in email_objects.get("empty_account_ids", []):
        empty_emails = _emails_list_result([])
        empty_threads = _threads_result([], emails)
        interactions.append(
            read_interaction(
                "emails",
                empty_emails,
                match_arguments={"account_id": account_id},
            )
        )
        interactions.append(
            read_interaction(
                "emails",
                empty_emails,
                match_arguments={"account_ids": [account_id]},
            )
        )
        interactions.append(
            read_interaction(
                "email_threads",
                empty_threads,
                match_arguments={"account_id": account_id},
            )
        )

    emails_by_query: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for email_id, email in emails.items():
        for query in email.get("search_queries", []):
            emails_by_query.setdefault(query, []).append((email_id, email))
    for query, matches in emails_by_query.items():
        matches.sort(key=lambda item: item[1]["timestamp"], reverse=True)
        interactions.append(
            read_interaction(
                "emails",
                _emails_list_result([_email_search_item(email_id, email) for email_id, email in matches]),
                match_query_contains=query,
            )
        )

    account_ids = sorted({email.get("account_id") for email in emails.values() if email.get("account_id")})
    for account_id in account_ids:
        account_emails = _emails_for_account(account_id, emails)
        if not account_emails:
            continue
        account_result = _emails_list_result(
            [_email_search_item(email_id, email) for email_id, email in account_emails]
        )
        interactions.append(
            read_interaction(
                "emails",
                account_result,
                match_arguments={"account_id": account_id},
            )
        )
        interactions.append(
            read_interaction(
                "emails",
                account_result,
                match_arguments={"account_ids": [account_id]},
            )
        )

    default_email = next(
        (email_id for email_id, email in emails.items() if email.get("is_default_search_result")),
        next(iter(emails)),
    )
    interactions.append(
        read_interaction(
            "emails",
            _emails_list_result([_email_search_item(default_email, emails[default_email])]),
            is_default=True,
        )
    )
    # With no keyword the live tool lists the mailbox newest first, narrowed to the call's date window.
    inbox = sorted(emails.items(), key=lambda item: item[1]["timestamp"], reverse=True)
    inbox_window = {
        "rows": "emails",
        "count": "count",
        "arguments": {
            "start_date_time": {"operator": "gte", "row": "timestamp", "type": "date"},
            "end_date_time": {"operator": "lte", "row": "timestamp", "type": "date"},
        },
    }
    interactions.extend(
        read_interaction(
            "emails",
            _emails_list_result([_email_search_item(email_id, email) for email_id, email in inbox]),
            is_default=True,
            match_arguments={"query": query},
            row_filters=inbox_window,
        )
        for query in (None, "")
    )

    threads_by_query: dict[str, list[str]] = {}
    for thread_id, thread in threads.items():
        for query in thread.get("search_queries", []):
            threads_by_query.setdefault(query, []).append(thread_id)
    for query, thread_ids in threads_by_query.items():
        interactions.append(
            read_interaction(
                "email_threads",
                _threads_result(thread_ids, emails, threads),
                match_query_contains=query,
            )
        )

    adams_thread_ids = [
        thread_id for thread_id, thread in threads.items() if thread.get("account_id") == "acc-adams-001"
    ]
    if adams_thread_ids:
        interactions.append(
            read_interaction(
                "email_threads",
                _threads_result(adams_thread_ids, emails, threads),
                match_arguments={"account_id": "acc-adams-001"},
            )
        )

    default_thread_id = next(iter(threads))
    interactions.append(
        read_interaction(
            "email_threads",
            _threads_result([default_thread_id], emails, threads),
            is_default=True,
        )
    )

    for email_id, email in emails.items():
        interactions.append(
            read_interaction(
                "get_email",
                {"email": _email_detail_payload(email_id, email)},
                match_arguments={"email_id": email_id},
            )
        )

    default_detail = _email_detail_payload(default_email, emails[default_email])
    interactions.append(read_interaction("get_email", {"email": default_detail}, is_default=True))

    for thread_id, thread in threads.items():
        if not thread.get("participants"):
            continue
        interactions.append(
            read_interaction(
                "get_thread_participants",
                {
                    "participants": thread["participants"],
                    "count": len(thread["participants"]),
                },
                match_arguments={"thread_id": thread_id},
            )
        )

    interactions.append(
        read_interaction(
            "get_thread_participants",
            {"participants": [], "count": 0},
            is_default=True,
        )
    )

    attachment_results = {
        attachment["attachment_id"]: {
            "attachment": {
                "attachment_id": attachment["attachment_id"],
                "filename": attachment["name"],
                "content_type": attachment["content_type"],
                "byte_count": attachment["size_bytes"],
                "text_available": bool(attachment.get("text")),
                "text": attachment.get("text", ""),
                "text_preview": attachment.get("text", "")[:500],
                "summary": attachment.get("summary", ""),
            }
        }
        for email in emails.values()
        for attachment in email.get("attachments", [])
    }
    interactions.extend(
        read_interaction("get_email_attachment", result, match_arguments={"attachment_id": attachment_id})
        for attachment_id, result in attachment_results.items()
    )
    interactions.extend(
        [
            read_interaction("get_email_attachment", attachment_results["att-001"], is_default=True),
            read_interaction(
                "manage_email",
                {"success": True, "action": "mark_read", "message_id": "em-adams-001"},
                access="write",
                data_updates={"emails": {"em-adams-001": {"read": True}}},
                match_query_contains="em-adams-001",
            ),
            read_interaction(
                "manage_email",
                {"success": True, "action": "mark_read", "message_id": "em-adams-001"},
                access="write",
                data_updates={"emails": {"em-adams-001": {"read": True}}},
                is_default=True,
            ),
        ]
    )

    dana_thread_id = "thread-dana-meeting-001"
    interactions.append(
        read_interaction(
            "send_email",
            {
                "success": True,
                "message_id": "em-dana-meeting-001",
                "thread_id": dana_thread_id,
                "available_goal_waits": [_same_thread_reply_goal_wait(dana_thread_id)],
                "action_handle": {
                    "kind": "email_message",
                    "origin": "agent",
                    "message_id": "em-dana-meeting-001",
                    "thread_id": dana_thread_id,
                },
            },
            access="write",
            data_updates={"sent_emails": {"em-dana-meeting-001": {"thread_id": dana_thread_id}}},
            match_query_contains="dana.lee@acme-corp.example",
        )
    )

    return interactions


def _meeting_search_item(
    meeting_id: str,
    meeting: dict[str, Any],
    *,
    account_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "uuid": meeting_id,
        "name": meeting["name"],
        "startDateTime": meeting["start"],
        "endDateTime": meeting["end"],
    }
    if primary_contact_id := meeting.get("primary_contact_id"):
        item["primaryContactId"] = primary_contact_id
    if (account_id := meeting.get("account_id")) and account_names and (account_name := account_names.get(account_id)):
        item["account"] = account_name
    if meeting.get("transcript"):
        item["hasTranscript"] = True
    if _meeting_is_completed(meeting):
        item["isCompleted"] = True
    elif meeting.get("start", "") >= _EVAL_REFERENCE_ISO:
        item["isUpcoming"] = True
    if meeting.get("is_customer_meeting"):
        item["isCustomerMeeting"] = True
    if attendees := meeting.get("attendees"):
        formatted_attendees = [
            {
                key: value
                for key, value in {"name": attendee.get("name"), "email": attendee.get("email")}.items()
                if value
            }
            for attendee in attendees
            if isinstance(attendee, dict)
        ]
        if formatted_attendees:
            item["attendees_count"] = len(formatted_attendees)
            item["internalOnly"] = False
            item["attendees"] = formatted_attendees
    return item


def _meeting_search_row_filters(meeting_objects: dict[str, Any], *, by_name: bool) -> dict[str, Any]:
    """The search_meetings arguments the live tool applies to each meeting: its start inside the date window, the
    listed uuids, the calendar's reps, and, where no query rule chose the meetings, a name contains match."""
    arguments: dict[str, Any] = {
        "start_date_time": {"operator": "gte", "row": "startDateTime", "type": "date"},
        "end_date_time": {"operator": "lte", "row": "startDateTime", "type": "date"},
        "meeting_uuids": {"operator": "in", "row": "uuid", "type": "string"},
        "rep_ids": {"operator": "overlaps", "values": meeting_objects["calendar_rep_ids"]},
    }
    if by_name:
        arguments["name"] = {"operator": "contains", "row": "name", "type": "string"}
    return {"rows": "meetings", "count": "count", "arguments": arguments}


def build_meeting_interactions(
    meeting_objects: dict[str, Any],
    read_interaction: ReadInteraction,
    *,
    account_names: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    meetings = meeting_objects["meetings"]
    if account_names is None:
        account_names = {
            account_id: account["name"] for account_id, account in load_record_objects()["accounts"].items()
        }
    interactions: list[dict[str, Any]] = []
    query_row_filters = _meeting_search_row_filters(meeting_objects, by_name=False)

    for query in [meeting_objects["empty_search_query"], *meeting_objects.get("empty_search_queries", [])]:
        interactions.append(
            read_interaction(
                "search_meetings",
                {"meetings": [], "count": 0},
                match_query_contains=query,
                row_filters=query_row_filters,
            )
        )

    meetings_by_query: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for meeting_id, meeting in meetings.items():
        for query in meeting.get("search_queries", []):
            meetings_by_query.setdefault(query, []).append((meeting_id, meeting))
    for query, matches in meetings_by_query.items():
        _sort_meeting_matches(query, matches)
        interactions.append(
            read_interaction(
                "search_meetings",
                {
                    "meetings": [
                        _meeting_search_item(meeting_id, meeting, account_names=account_names)
                        for meeting_id, meeting in matches
                    ],
                    "count": len(matches),
                },
                match_query_contains=query,
                row_filters=query_row_filters,
            )
        )

    default_meetings = sorted(meetings.items(), key=lambda item: item[1]["start"], reverse=True)
    interactions.append(
        read_interaction(
            "search_meetings",
            {
                "meetings": [
                    _meeting_search_item(meeting_id, meeting, account_names=account_names)
                    for meeting_id, meeting in default_meetings
                ],
                "count": len(default_meetings),
            },
            is_default=True,
            row_filters=_meeting_search_row_filters(meeting_objects, by_name=True),
        )
    )

    for meeting_id, meeting in meetings.items():
        if note := meeting.get("note"):
            interactions.append(
                read_interaction(
                    "get_meeting_note",
                    {
                        "meeting_uuid": meeting_id,
                        "note": note,
                        "summary": meeting.get("summary"),
                        "action_items": meeting.get("action_items", []),
                    },
                    match_query_contains=meeting_id,
                )
            )

    transcript_meetings = [
        (meeting_id, meeting) for meeting_id, meeting in meetings.items() if meeting.get("transcript")
    ]
    for meeting_id, meeting in transcript_meetings:
        interactions.extend(
            [
                read_interaction(
                    "get_transcript",
                    {
                        "meeting_uuid": meeting_id,
                        "transcript": meeting["transcript"],
                        "truncated": False,
                    },
                    match_query_contains=meeting_id,
                ),
                read_interaction(
                    "get_transcript_summary",
                    {
                        "meeting_uuid": meeting_id,
                        "summary": meeting["summary"],
                        "action_items": meeting["action_items"],
                    },
                    match_query_contains=meeting_id,
                ),
            ]
        )

    # Transcript search matches each transcript's meeting keywords with its opening lines and each topic keyword
    # with the lines that raise that topic; anything else finds no transcript text.
    transcripts_by_query: dict[str, list[tuple[str, dict[str, Any], str]]] = {}
    for meeting_id, meeting in transcript_meetings:
        for query in meeting["search_queries"]:
            transcripts_by_query.setdefault(query, []).append((meeting_id, meeting, meeting["transcript_snippet"]))
        for query, snippet in meeting.get("transcript_topic_snippets", {}).items():
            transcripts_by_query.setdefault(query, []).append((meeting_id, meeting, snippet))
    interactions.extend(
        read_interaction(
            "search_transcripts",
            {
                "results": [
                    {
                        "meeting_id": meeting_id,
                        "meeting_name": meeting["name"],
                        "timestamp": meeting["start"],
                        "snippet": snippet,
                        "participants": [attendee["name"] for attendee in meeting["attendees"]],
                    }
                    for meeting_id, meeting, snippet in matches
                ],
                "total": len(matches),
            },
            match_query_contains=query,
        )
        for query, matches in transcripts_by_query.items()
    )
    interactions.append(read_interaction("search_transcripts", {"results": [], "total": 0}, no_match="empty"))

    for meeting_id, meeting in meetings.items():
        if meeting.get("transcript"):
            continue
        interactions.append(
            read_interaction(
                "get_transcript",
                {
                    "meeting_uuid": meeting_id,
                    "transcript": None,
                    "available": False,
                },
                match_query_contains=meeting_id,
            )
        )
        if meeting.get("summary"):
            interactions.append(
                read_interaction(
                    "get_transcript_summary",
                    {
                        "meeting_uuid": meeting_id,
                        "summary": meeting["summary"],
                        "action_items": meeting.get("action_items", []),
                    },
                    match_query_contains=meeting_id,
                )
            )
        else:
            interactions.append(
                read_interaction(
                    "get_transcript_summary",
                    {
                        "meeting_uuid": meeting_id,
                        "summary": None,
                        "action_items": [],
                        "available": False,
                    },
                    match_query_contains=meeting_id,
                )
            )
        if not meeting.get("note"):
            interactions.append(
                read_interaction(
                    "get_meeting_note",
                    {
                        "meeting_uuid": meeting_id,
                        "note": None,
                        "available": False,
                    },
                    match_query_contains=meeting_id,
                )
            )

    default_transcript = next(
        ((meeting_id, meeting) for meeting_id, meeting in transcript_meetings if meeting.get("is_default_transcript")),
        None,
    )
    if default_transcript is None:
        customer_transcripts = [
            (meeting_id, meeting) for meeting_id, meeting in transcript_meetings if meeting.get("is_customer_meeting")
        ]
        candidates = customer_transcripts or transcript_meetings
        default_transcript = max(candidates, key=lambda item: item[1]["start"], default=None)
    if default_transcript:
        meeting_id, meeting = default_transcript
        interactions.extend(
            [
                read_interaction(
                    "get_transcript",
                    {
                        "meeting_uuid": meeting_id,
                        "transcript": meeting["transcript"],
                        "truncated": False,
                    },
                    is_default=True,
                ),
                read_interaction(
                    "get_transcript_summary",
                    {
                        "meeting_uuid": meeting_id,
                        "summary": meeting["summary"],
                        "action_items": meeting["action_items"],
                    },
                    is_default=True,
                ),
                read_interaction(
                    "get_meeting_note",
                    {
                        "meeting_uuid": meeting_id,
                        "note": meeting.get("note", ""),
                        "summary": meeting["summary"],
                        "action_items": meeting["action_items"],
                    },
                    is_default=True,
                ),
            ]
        )

    interactions.extend(
        [
            read_interaction(
                "check_availability",
                {
                    "free_slots": [
                        {
                            "start": "2026-07-16T14:00:00+00:00",
                            "end": "2026-07-16T15:00:00+00:00",
                            "duration_minutes": 60,
                        }
                    ]
                },
                is_default=True,
            ),
            read_interaction(
                "create_meeting",
                {
                    "meeting": {
                        "uuid": "mtg-new-001",
                        "name": "Q3 Roadmap Discussion",
                        "startDateTime": "2026-07-16T14:00:00+00:00",
                        "meetingLink": "https://meet.example.com/abc-defg-hij",
                    },
                    "attendeeEmails": ["john.carter@example.com"],
                    "sendUpdates": "all",
                },
                access="write",
                data_updates={"meetings": {"mtg-new-001": {"name": "Q3 Roadmap Discussion"}}},
                is_default=True,
            ),
            read_interaction(
                "manage_recording_bot",
                {"success": True, "action": "schedule", "meeting_uuid": "mtg-standup-001"},
                access="write",
                data_updates={"meetings": {"mtg-standup-001": {"recording_bot": "scheduled"}}},
                match_query_contains="mtg-standup-001",
            ),
            read_interaction(
                "manage_recording_bot",
                {"success": True, "action": "schedule", "meeting_uuid": "mtg-standup-001"},
                access="write",
                data_updates={"meetings": {"mtg-standup-001": {"recording_bot": "scheduled"}}},
                is_default=True,
            ),
        ]
    )

    return interactions


def build_mention_context_interactions(
    records: dict[str, Any],
    meeting_objects: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    """Resolve mention references to the same data the record and meeting tools return for that id."""
    environment_meetings = meeting_objects["meetings"]
    payloads: list[tuple[str, str, dict[str, Any]]] = [
        (
            "account",
            account_id,
            _account_record_payload(
                account_id,
                account,
                metrics=_account_metric_payload(account_id, environment_meetings),
            ),
        )
        for account_id, account in records["accounts"].items()
    ]
    payloads.extend(
        ("contact", contact_id, _contact_record_payload(contact_id, contact))
        for contact_id, contact in records["contacts"].items()
    )
    payloads.extend(
        ("opportunity", opp_id, _opportunity_record_payload(opp_id, opp))
        for opp_id, opp in records["opportunities"].items()
    )
    meeting_fields = (
        "name",
        "start",
        "account_id",
        "primary_contact_id",
        "attendees",
        "summary",
        "note",
        "action_items",
    )
    payloads.extend(
        ("meeting", meeting_id, {"id": meeting_id, **{key: meeting[key] for key in meeting_fields if key in meeting}})
        for meeting_id, meeting in environment_meetings.items()
    )
    interactions = [
        read_interaction(
            "get_mention_context",
            json.dumps(payload, indent=2),
            match_arguments={"mention_type": mention_type, "mention_id": mention_id},
        )
        for mention_type, mention_id, payload in payloads
    ]
    # Like the live tool, an id of a type the environment resolves that names no record is not found.
    interactions.extend(
        read_interaction(
            "get_mention_context",
            "",
            match_arguments={"mention_type": mention_type},
            is_default=True,
            raises={
                "error_type": "ToolError",
                "message": f"No {mention_type} found for id `{{mention_id}}`. It may have been deleted, or it is not "
                "visible to this workspace.",
            },
        )
        for mention_type in dict.fromkeys(mention_type for mention_type, _, _ in payloads)
    )
    return interactions


def _hand_out_account_uuids(value: Any, account_key: re.Pattern[str]) -> Any:
    if isinstance(value, str):
        return account_key.sub(lambda match: eval_account_key_to_uuid(match.group(0)), value)
    if isinstance(value, dict):
        return {key: _hand_out_account_uuids(item, account_key) for key, item in value.items()}
    if isinstance(value, list):
        return [_hand_out_account_uuids(item, account_key) for item in value]
    return value


def build_core_interactions(read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    """Build the core interactions; every account id they hand out is the account's canonical Syncly UUID.

    Syncly account tools accept only UUID account ids, so results and written state carry the UUID while initial
    state, collection keys, and match rules keep the readable key (the environment's key resolver maps UUIDs back).
    """
    account_key = re.compile(r"\b(?:" + "|".join(re.escape(key) for key in load_record_objects()["accounts"]) + r")\b")
    return [
        {
            **interaction,
            **{
                field: _hand_out_account_uuids(interaction[field], account_key)
                for field in ("result", "data_updates")
                if field in interaction
            },
        }
        for interaction in _core_interactions(read_interaction)
    ]


def _core_interactions(read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    return [
        *build_record_interactions(load_record_objects(), read_interaction),
        *build_mention_context_interactions(load_record_objects(), load_meeting_objects(), read_interaction),
        *build_email_interactions(load_email_objects(), read_interaction),
        *build_email_catalog_interactions(load_email_objects(), load_record_objects(), read_interaction),
        *build_meeting_interactions(load_meeting_objects(), read_interaction),
        *build_task_interactions(load_task_objects(), read_interaction),
        *build_research_interactions(load_research_objects(), read_interaction),
        *build_knowledge_interactions(load_knowledge_objects(), read_interaction),
        *build_slack_interactions(load_slack_objects(), read_interaction),
        read_interaction(
            "ask_question",
            {
                "answers": [
                    {
                        "question_id": "default",
                        "selected_option_ids": ["default"],
                        "freeform_text": None,
                    }
                ]
            },
            is_default=True,
        ),
    ]
