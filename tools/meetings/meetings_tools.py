from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.base_client import depends_on_client
from framework.context.tool_context import get_effective_user_subject
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.llm.model_registry import LLMGenerationConfig
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import (
    EMAIL_PATTERN as _EMAIL_PATTERN,
    EMAIL_RE,
    EmailAddress,
    require_iso_datetime_tz,
    validate_exact_string,
    validate_integer_range,
    validate_non_empty_string,
)
from tools._record_metadata import load_field_mappings
from tools.meetings.transcript_summary import (
    ConfiguredMeetingContext,
    SummarySection,
    TranscriptSummaryMode,
    extract_transcript_text,
)
from tools.records.queries import UPSERT_FIELD_OBJECT_VALUE_MUTATION
from tools.users.user_helpers import fetch_users, match_users_by_name

logger = get_logger()

CalendarUpdateScope = Literal["INSTANCE", "SERIES"]
SendUpdates = Literal["all", "externalOnly", "none"]
ResponseStatus = Literal["needsAction", "declined", "tentative", "accepted"]
BotAction = Literal["schedule", "remove"]
DEFAULT_CREATE_MEETING_SEND_UPDATES: SendUpdates = "all"
SELF_REP_ID = "self"
GLOBAL_REP_ID = "all"
MAX_MEETING_UUIDS = 100
MAX_ATTENDEE_EMAILS = 100
MAX_MEETING_ATTACHMENTS = 20
MEETING_ATTACHMENT_FIELDS = frozenset({"file_id", "name"})
MAX_AVAILABILITY_RANGE_DAYS = 62
MAX_ATTENDEE_FILTER_SCAN = 500
MEETING_SEARCH_PAGE_SIZE = 100
MAX_TRANSCRIPT_TEXT_CHARS = 40_000
EMAIL_PATTERN = _EMAIL_PATTERN
MeetingSearchLimit = Annotated[int, Field(ge=1, le=100)]
AvailabilityDurationMinutes = Annotated[int, Field(ge=1, le=480)]
TranscriptSearchLimit = Annotated[int, Field(ge=1, le=50)]
TranscriptSearchDays = Annotated[int, Field(ge=1, le=365)]
MeetingUuidList = Annotated[list[str], Field(min_length=1, max_length=MAX_MEETING_UUIDS)]
AttendeeEmailList = Annotated[list[EmailAddress], Field(min_length=1, max_length=MAX_ATTENDEE_EMAILS)]


class MeetingAttachment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(min_length=1)
    name: str | None = Field(default=None, min_length=1)


MeetingAttachmentList = Annotated[list[MeetingAttachment], Field(max_length=MAX_MEETING_ATTACHMENTS)]


# ---------- Helpers ----------


def _require_current_human_subject_for_calendar(*, tool_name: str) -> None:
    if get_effective_user_subject() is None:
        raise ToolError(
            "Current user context is required to scope calendar results.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )


def _parse_optional_iso_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _validate_time_range(
    start_datetime: str,
    end_datetime: str,
    *,
    tool_name: str,
    max_days: int | None = None,
) -> tuple[datetime, datetime]:
    start = require_iso_datetime_tz(start_datetime, field_name="start_date_time", tool_name=tool_name)
    end = require_iso_datetime_tz(end_datetime, field_name="end_date_time", tool_name=tool_name)
    if end <= start:
        raise ToolError(
            "end_date_time must be after start_date_time.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if max_days is not None and end - start > timedelta(days=max_days):
        raise ToolError(
            f"Date range cannot exceed {max_days} days.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return start, end


def _validate_email_address(email: str, *, field_name: str, tool_name: str) -> str:
    if not isinstance(email, str):
        raise ToolError(f"{field_name} must be a string.", tool_name=tool_name)
    if not email:
        raise ToolError(f"{field_name} is required.", tool_name=tool_name)
    if email != email.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace.", tool_name=tool_name)
    if not EMAIL_RE.fullmatch(email):
        raise ToolError(f"{field_name} contains an invalid email address: {email}", tool_name=tool_name)
    return email


def _validate_email_list(
    emails: list[str] | None,
    *,
    field_name: str,
    tool_name: str,
    max_count: int = MAX_ATTENDEE_EMAILS,
    empty_message: str | None = None,
) -> list[str] | None:
    if emails is None:
        return None
    if not isinstance(emails, list):
        raise ToolError(f"{field_name} must be a list of email addresses.", tool_name=tool_name)
    if not emails:
        raise ToolError(
            empty_message or f"{field_name} must include at least one email address.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if len(emails) > max_count:
        raise ToolError(f"{field_name} cannot include more than {max_count} email addresses.", tool_name=tool_name)

    addresses: list[str] = []
    seen: set[str] = set()
    for email in emails:
        address = _validate_email_address(email, field_name=f"{field_name}[]", tool_name=tool_name)
        dedupe_key = address.lower()
        if dedupe_key in seen:
            raise ToolError(f"{field_name} contains duplicate email address `{address}`", tool_name=tool_name)
        seen.add(dedupe_key)
        addresses.append(address)

    return addresses


def _validate_meeting_uuid_list(meeting_uuids: list[str], *, tool_name: str) -> list[str]:
    if not isinstance(meeting_uuids, list):
        raise ToolError("meeting_uuids must be a list of UUID strings.", tool_name=tool_name)
    if not meeting_uuids:
        raise ToolError("meeting_uuids must include at least one UUID.", tool_name=tool_name)

    validated: list[str] = []
    seen: set[str] = set()
    for meeting_uuid in meeting_uuids:
        candidate = validate_exact_string(
            meeting_uuid,
            field_name="meeting_uuids[]",
            tool_name=tool_name,
        )
        if candidate in seen:
            raise ToolError(f"meeting_uuids contains duplicate id `{candidate}`", tool_name=tool_name)
        seen.add(candidate)
        validated.append(candidate)

    if len(validated) > MAX_MEETING_UUIDS:
        raise ToolError(f"meeting_uuids cannot include more than {MAX_MEETING_UUIDS} ids.", tool_name=tool_name)
    return validated


def _validate_calendar_rep_ids(rep_ids: list[str] | None, *, tool_name: str) -> list[str] | None:
    if rep_ids is None:
        return None
    if not isinstance(rep_ids, list):
        raise ToolError("rep_ids must be a list of strings", tool_name=tool_name)
    if not rep_ids:
        return None

    validated: list[str] = []
    for rep_id in rep_ids:
        if not isinstance(rep_id, str) or not rep_id:
            raise ToolError("rep_ids must be a list of strings", tool_name=tool_name)
        if rep_id != rep_id.strip():
            raise ToolError("rep_ids[] cannot contain surrounding whitespace", tool_name=tool_name)
        if rep_id == GLOBAL_REP_ID:
            return []
        if rep_id == SELF_REP_ID:
            _require_current_human_subject_for_calendar(tool_name=tool_name)

        if rep_id in validated:
            raise ToolError(f"rep_ids contains duplicate id `{rep_id}`", tool_name=tool_name)
        validated.append(rep_id)

    return validated


def _matching_attendees(attendees: list[dict[str, Any]], attendee_email: str | None) -> list[dict[str, Any]]:
    if attendee_email is None:
        return attendees
    needle = attendee_email.lower()
    return [a for a in attendees if (a.get("email") or "").lower() == needle]


def _format_attendee_for_result(attendee: dict[str, Any]) -> dict[str, Any]:
    return {
        k: v
        for k, v in {
            "name": attendee.get("name"),
            "email": attendee.get("email"),
            "internal": attendee.get("isInternal"),
            "responseStatus": attendee.get("responseStatus"),
        }.items()
        if v is not None
    }


def _meeting_purpose_custom_fields(custom_fields: Any) -> dict[str, Any] | None:
    """Return the calendar-safe custom field payload, ignoring malformed values."""
    if not isinstance(custom_fields, dict):
        return None
    meeting_purpose = custom_fields.get("meeting_purpose")
    if not isinstance(meeting_purpose, dict) or "value" not in meeting_purpose:
        return None
    return {"meeting_purpose": dict(meeting_purpose)}


def _restore_meeting_purpose_custom_field(meeting: dict[str, Any], context: dict[str, Any]) -> None:
    """Fill meeting_purpose from search context only when detail data did not provide the key."""
    context_custom_fields = _meeting_purpose_custom_fields(context.get("customFields"))
    if context_custom_fields is None:
        return
    if "customFields" not in meeting:
        meeting["customFields"] = context_custom_fields
        return

    custom_fields = meeting.get("customFields")
    if not isinstance(custom_fields, dict):
        return
    if "meeting_purpose" not in custom_fields:
        custom_fields["meeting_purpose"] = context_custom_fields["meeting_purpose"]


def _format_meeting(meeting: dict) -> dict:
    """Flatten meeting data into a compact LLM-friendly dict, omitting null values.

    Handles both full meeting objects (``Meeting`` from ``meeting(uuid)``,
    ``meetingsByUuids``, and mutation responses, where uuid/name/startDateTime/
    endDateTime are all ``String!`` / ``ID!``) and lightweight search results
    (``SynclyMeetingSearchResult`` from ``searchSynclyMeetings``, where the
    same four fields are nullable per the schema). All four keys are present
    in either case because every query/mutation in this module selects them;
    a missing key indicates a server bug and should propagate.

    Nullable values on the search path are handled below: when start/end fail
    to parse, the function returns the minimal {uuid, name, startDateTime,
    endDateTime} dict (uuid/name may be ``None``).
    """
    start_raw = meeting["startDateTime"]
    end_raw = meeting["endDateTime"]
    uuid = meeting["uuid"]
    name = meeting["name"]

    start = _parse_optional_iso_datetime(start_raw)
    end = _parse_optional_iso_datetime(end_raw)
    if start is None or end is None:
        return {
            "uuid": uuid,
            "name": name,
            "startDateTime": start_raw,
            "endDateTime": end_raw,
        }
    duration = int((end - start).total_seconds() / 60)
    attendees = meeting.get("attendees") or []

    result: dict[str, Any] = {
        "uuid": uuid,
        "name": name,
        "startDateTime": start_raw,
        "endDateTime": end_raw,
        "date": start.strftime("%Y-%m-%d"),
        "day": start.strftime("%A"),
        "time": start.strftime("%I:%M %p"),
        "duration_min": duration,
        "timezone": meeting.get("timezone", "UTC"),
        "is_recurring": meeting.get("isRecurring", False),
    }

    if attendees:
        result["attendees_count"] = len(attendees)
        result["internalOnly"] = all(a.get("isInternal") for a in attendees)
        result["attendees"] = [_format_attendee_for_result(a) for a in attendees]

    if meeting.get("hasBotScheduled") is not None:
        result["has_bot_scheduled"] = meeting["hasBotScheduled"]
    if meeting.get("description"):
        result["description"] = meeting["description"]
    if meeting.get("meetingLink"):
        result["meeting_link"] = meeting["meetingLink"]

    custom_fields = _meeting_purpose_custom_fields(meeting.get("customFields"))
    if custom_fields is not None:
        result["customFields"] = custom_fields

    # Account info: search results use "accounts", full objects no longer provide closestRecord.
    accounts = meeting.get("accounts")
    if isinstance(accounts, list) and accounts:
        result["account"] = accounts[0].get("accountName", "")

    return result


async def _fetch_meeting_for_update(uuid: str) -> dict[str, Any] | None:
    """Fetch a single meeting's full details via ``meeting(uuid)``."""
    data = await execute_graphql(
        "MeetingDetail",
        MEETING_DETAIL_QUERY,
        {"uuid": uuid},
        tool_name="update_meeting",
    )
    return data.get("meeting") if isinstance(data, dict) else None


async def _fetch_raw_meetings_by_uuid(
    uuids: list[str],
    *,
    include_custom_fields: bool = False,
) -> list[dict[str, Any]]:
    """Batch-fetch full meeting details in a single GraphQL call."""
    if not uuids:
        return []
    data = await execute_graphql(
        "MeetingsByUuids",
        _meetings_batch_query(include_custom_fields=include_custom_fields),
        {"uuids": uuids},
        tool_name="search_meetings",
    )
    meetings = (data.get("meetingsByUuids") or []) if isinstance(data, dict) else []
    valid_meetings = [meeting for meeting in meetings if isinstance(meeting, dict)]
    meetings_by_uuid = {meeting.get("uuid"): meeting for meeting in valid_meetings}
    return [meetings_by_uuid[uuid] for uuid in uuids if uuid in meetings_by_uuid]


async def _fetch_meetings_by_uuid(
    uuids: list[str],
    *,
    attendee_email: str | None = None,
    external_only: bool | None = None,
    internal_only: bool | None = None,
    response_status: str | None = None,
) -> dict[str, Any]:
    """Batch-fetch and format full meeting details."""
    meetings = await _fetch_raw_meetings_by_uuid(uuids, include_custom_fields=True)
    found = {meeting.get("uuid") for meeting in meetings}
    missing = [uuid for uuid in uuids if uuid not in found]
    if missing:
        raise ToolError(
            f"meeting_uuids not found: {', '.join(missing)}",
            tool_name="search_meetings",
            is_retryable=False,
            error_type="MEETING_NOT_FOUND",
        )
    if any(v is not None for v in (attendee_email, external_only, internal_only, response_status)):
        meetings = _apply_client_side_filters(
            meetings,
            attendee_email=attendee_email,
            external_only=external_only,
            internal_only=internal_only,
            response_status=response_status,
        )
    formatted = [_format_meeting(m) for m in meetings]
    return {"count": len(formatted), "meetings": formatted}


def _apply_client_side_filters(
    meetings: list[dict[str, Any]],
    *,
    attendee_email: str | None = None,
    external_only: bool | None = None,
    internal_only: bool | None = None,
    response_status: str | None = None,
) -> list[dict[str, Any]]:
    """Filter full meeting dicts by attendee fields not available in the search index."""
    out: list[dict[str, Any]] = []
    for m in meetings:
        attendees = m.get("attendees") or []

        attendees_for_response_status = attendees
        if attendee_email:
            attendees_for_response_status = _matching_attendees(attendees, attendee_email)
            if not attendees_for_response_status:
                continue
        if external_only and (not attendees or all(a.get("isInternal") for a in attendees)):
            continue
        if internal_only and (not attendees or any(not a.get("isInternal") for a in attendees)):
            continue
        if response_status and not any(
            a.get("responseStatus") == response_status for a in attendees_for_response_status
        ):
            continue

        out.append(m)

    logger.debug(
        "Applied meeting client-side detail filters",
        event="meeting_detail_filters_applied",
        data={
            "input_count": len(meetings),
            "output_count": len(out),
            "attendee_email_filter": attendee_email is not None,
            "external_only": external_only,
            "internal_only": internal_only,
            "response_status": response_status,
        },
    )
    return out


def _meeting_ids_from_search_rows(rows: list[dict[str, Any]]) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        meeting_id = row.get("uuid") or row.get("meetingId")
        if isinstance(meeting_id, str) and meeting_id and meeting_id not in seen:
            seen.add(meeting_id)
            ids.append(meeting_id)
    return ids


def _search_context_by_meeting_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    context_by_id: dict[str, dict[str, Any]] = {}
    for meeting in rows:
        if not isinstance(meeting, dict):
            continue
        context: dict[str, Any] = {}
        accounts = meeting.get("accounts")
        if isinstance(accounts, list):
            context["accounts"] = accounts
        custom_fields = _meeting_purpose_custom_fields(meeting.get("customFields"))
        if custom_fields is not None:
            context["customFields"] = custom_fields
        if not context:
            continue
        for meeting_id in (
            meeting.get("uuid"),
            meeting.get("meetingId"),
            meeting.get("sourceRecordId"),
        ):
            if isinstance(meeting_id, str) and meeting_id:
                context_by_id[meeting_id] = context
    return context_by_id


def _restore_search_context(
    meetings: list[dict[str, Any]],
    context_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Restore search-only context after detail fetches.

    Detail account keys win over search accounts, including explicit empty
    lists and malformed values. Absent account keys are restored from search
    rows because batch detail results may not carry account context. Existing
    ``customFields`` keys with non-dict/null values are preserved. Existing
    ``meeting_purpose`` keys, including explicit ``None``, win over search
    context; absent keys are filled from search rows.
    """
    restored: list[dict[str, Any]] = []
    for meeting in meetings:
        if not isinstance(meeting, dict):
            continue
        restored_meeting = dict(meeting)
        accounts = restored_meeting.get("accounts")
        if isinstance(accounts, list):
            restored_meeting["accounts"] = list(accounts)
        custom_fields = restored_meeting.get("customFields")
        if isinstance(custom_fields, dict):
            restored_meeting["customFields"] = dict(custom_fields)
        for meeting_id in (
            restored_meeting.get("uuid"),
            restored_meeting.get("meetingId"),
            restored_meeting.get("sourceRecordId"),
        ):
            if not isinstance(meeting_id, str) or not meeting_id:
                continue
            context = context_by_id.get(meeting_id)
            if context is None:
                continue
            if "accounts" in context and "accounts" not in restored_meeting:
                restored_meeting["accounts"] = context["accounts"]
            _restore_meeting_purpose_custom_field(restored_meeting, context)
            break
        restored.append(restored_meeting)
    return restored


async def _fetch_detailed_search_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fetch full meeting details for search-index hits and retain search-only calendar context."""
    detailed = await _fetch_raw_meetings_by_uuid(_meeting_ids_from_search_rows(rows))
    return _restore_search_context(detailed, _search_context_by_meeting_id(rows))


def _pagination_total(payload: dict[str, Any]) -> int | None:
    pagination = payload.get("pagination") if isinstance(payload, dict) else None
    total = pagination.get("total") if isinstance(pagination, dict) else None
    return total if isinstance(total, int) else None


async def _search_meetings_with_detail_filters(
    *,
    search_input: dict[str, Any],
    limit: int,
    attendee_email: str | None,
    external_only: bool | None,
    internal_only: bool | None,
    response_status: str | None,
    tool_name: str,
) -> dict[str, Any]:
    matched: list[dict[str, Any]] = []
    searched_count = 0
    source_total: int | None = None
    offset = 0

    while searched_count < MAX_ATTENDEE_FILTER_SCAN and len(matched) < limit:
        page_input = {
            **search_input,
            "limit": min(MEETING_SEARCH_PAGE_SIZE, MAX_ATTENDEE_FILTER_SCAN - searched_count),
            "offset": offset,
        }
        data = await execute_graphql(
            "SearchSynclyMeetings",
            SEARCH_MEETINGS_QUERY,
            {"input": page_input},
            tool_name=tool_name,
        )
        payload = data.get("searchSynclyMeetings", {}) if isinstance(data, dict) else {}
        raw = [row for row in (payload.get("data") or []) if isinstance(row, dict)]
        if source_total is None:
            source_total = _pagination_total(payload)
        if not raw:
            break

        searched_count += len(raw)
        detailed = await _fetch_detailed_search_rows(raw)
        matched.extend(
            _apply_client_side_filters(
                detailed,
                attendee_email=attendee_email,
                external_only=external_only,
                internal_only=internal_only,
                response_status=response_status,
            )
        )

        offset += len(raw)
        if len(raw) < page_input["limit"] or (source_total is not None and searched_count >= source_total):
            break

    has_more = source_total is not None and searched_count < source_total
    if searched_count >= MAX_ATTENDEE_FILTER_SCAN and (source_total is None or searched_count < source_total):
        has_more = True

    formatted = [_format_meeting(m) for m in matched[:limit]]
    filtering: dict[str, Any] = {
        "searched_count": searched_count,
        "source_total": source_total,
        "scan_limit": MAX_ATTENDEE_FILTER_SCAN,
        "partial": has_more,
    }
    if has_more:
        filtering["partial_reason"] = (
            "scan_limit_reached"
            if searched_count >= MAX_ATTENDEE_FILTER_SCAN
            else "result_limit_reached_before_source_exhausted"
        )
    return {
        "count": len(formatted),
        "total": len(matched) if not has_more else None,
        "limit": limit,
        "meetings": formatted,
        "has_more": has_more,
        "filtering": filtering,
    }


async def _get_meeting_purpose_field_mapping(*, tool_name: str) -> tuple[str, list[dict[str, Any]]]:
    """Load the meeting_purpose custom field mapping and options."""
    mappings = await load_field_mappings("meetings", tool_name=tool_name)

    # Exact-name match on `meeting_purpose` — the field name is fixed by the
    # warehouse schema, so we don't want the records-side fuzzy fallback on
    # `label`/`id`.
    purpose_field = next(
        (mapping for mapping in mappings if isinstance(mapping, dict) and mapping.get("name") == "meeting_purpose"),
        None,
    )
    if purpose_field is None:
        raise ToolError("`meeting_purpose` field mapping not found for meetings", tool_name=tool_name)

    field_id = purpose_field.get("id")
    if field_id is None:
        raise ToolError("`meeting_purpose` field mapping is missing id", tool_name=tool_name)

    metadata = purpose_field.get("metadata")
    options = metadata.get("options") if isinstance(metadata, dict) else []
    if not isinstance(options, list):
        options = []

    field_options: list[dict[str, Any]] = []
    for option in options:
        if not isinstance(option, dict):
            continue
        value = option.get("value")
        if value is None:
            continue
        field_options.append(
            {
                "value": str(value),
                "label": str(option.get("label") or value),
                "color": option.get("color"),
            }
        )

    return str(field_id), field_options


def _resolve_meeting_purpose_value(
    *,
    purpose_name: str | None,
    purpose_uuid: str | None,
    options: list[dict[str, Any]],
    tool_name: str,
) -> dict[str, Any]:
    """Resolve user-provided purpose_name/purpose_uuid to a concrete option value."""
    if purpose_uuid is not None:
        if not purpose_uuid:
            raise ToolError("purpose_uuid cannot be empty", tool_name=tool_name)
        if purpose_uuid != purpose_uuid.strip():
            raise ToolError("purpose_uuid cannot contain surrounding whitespace", tool_name=tool_name)

        if not options:
            return {"value": purpose_uuid, "label": purpose_uuid, "color": None}

        exact = next((opt for opt in options if opt["value"] == purpose_uuid), None)
        if exact:
            return exact

        available = [opt["value"] for opt in options]
        raise ToolError(
            f"Unknown purpose_uuid '{purpose_uuid}'. Available values: {available}",
            tool_name=tool_name,
        )

    if purpose_name is None:
        raise ToolError("Provide purpose_name or purpose_uuid.", tool_name=tool_name)

    needle = purpose_name.strip().lower()
    if not needle:
        raise ToolError("purpose_name cannot be empty", tool_name=tool_name)

    exact = next(
        (opt for opt in options if opt["label"].lower() == needle or opt["value"].lower() == needle),
        None,
    )
    if exact:
        return exact

    available = [opt["label"] for opt in options]
    raise ToolError(
        f"No purpose matching '{purpose_name}'. Available: {available}",
        tool_name=tool_name,
    )


def _calendar_attachments_payload(
    attachments: list[MeetingAttachment | dict[str, Any]] | None,
    *,
    tool_name: str,
) -> list[dict[str, str | None]] | None:
    if attachments is None:
        return None
    if not attachments:
        return None
    if not isinstance(attachments, list):
        raise ToolError("attachments must be a list of {file_id, name} objects.", tool_name=tool_name)
    if len(attachments) > MAX_MEETING_ATTACHMENTS:
        raise ToolError(
            f"attachments cannot include more than {MAX_MEETING_ATTACHMENTS} files.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    mapped: list[dict[str, str | None]] = []
    for index, attachment in enumerate(attachments):
        if isinstance(attachment, MeetingAttachment):
            file_id = attachment.file_id
            name = attachment.name
        elif isinstance(attachment, dict):
            unsupported_fields = sorted(set(attachment) - MEETING_ATTACHMENT_FIELDS)
            if unsupported_fields:
                field_list = ", ".join(unsupported_fields)
                raise ToolError(f"attachments[{index}] contains unsupported fields: {field_list}", tool_name=tool_name)
            file_id = attachment.get("file_id")
            name = attachment.get("name")
        else:
            raise ToolError(f"attachments[{index}] must be an object.", tool_name=tool_name)

        file_id = validate_exact_string(
            file_id,
            field_name=f"attachments[{index}].file_id",
            tool_name=tool_name,
        )
        if name is not None and not isinstance(name, str):
            raise ToolError(f"attachments[{index}].name must be a string when provided.", tool_name=tool_name)
        if isinstance(name, str) and (not name or name != name.strip()):
            raise ToolError(
                f"attachments[{index}].name must be a non-empty string without surrounding whitespace.",
                tool_name=tool_name,
            )
        mapped.append({"fileId": file_id, "name": name})

    return mapped


# ---------- GraphQL Documents ----------


SEARCH_MEETINGS_QUERY = """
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
}
"""

MEETING_DETAIL_QUERY = """
query MeetingDetail($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled
    attendees { name email isInternal responseStatus }
  }
}
"""


MEETINGS_BATCH_QUERY = """
query MeetingsByUuids($uuids: [ID!]!) {
  meetingsByUuids(uuids: $uuids) {
    uuid sourceRecordId name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled
    attendees { name email isInternal responseStatus }
  }
}
"""

MEETINGS_BATCH_WITH_CUSTOM_FIELDS_QUERY = """
query MeetingsByUuids($uuids: [ID!]!) {
  meetingsByUuids(uuids: $uuids) {
    uuid sourceRecordId name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled customFields
    attendees { name email isInternal responseStatus }
  }
}
"""


def _meetings_batch_query(*, include_custom_fields: bool) -> str:
    return MEETINGS_BATCH_WITH_CUSTOM_FIELDS_QUERY if include_custom_fields else MEETINGS_BATCH_QUERY


CREATE_MEETING_MUTATION = """
mutation NewMeeting($input: NewMeetingInput!) {
  newMeeting(input: $input) {
    meeting { uuid name meetingLink timezone startDateTime endDateTime isRecurring }
  }
}
"""

UPDATE_MEETING_MUTATION = """
mutation UpdateMeeting($input: UpdateMeetingCalendarInput!) {
  updateMeeting(input: $input) {
    success
    updatedEventId
    meeting { uuid name meetingLink timezone startDateTime endDateTime isRecurring }
    errors
  }
}
"""

DELETE_MEETING_MUTATION = """
mutation DeleteMeeting($input: DeleteMeetingCalendarInput!) {
  deleteMeeting(input: $input) {
    success
    deletedEventId
    deletedMeetingsCount
    errors
  }
}
"""

SCHEDULE_BOT_FOR_MEETING_MUTATION = """
mutation ScheduleBotForMeeting($input: ScheduleBotForMeetingInput!) {
  scheduleBotForMeeting(input: $input) {
    success
    botsCreated
    botIds
    errors
  }
}
"""

DELETE_BOT_FOR_MEETING_MUTATION = """
mutation DeleteBotForMeeting($input: DeleteBotForMeetingInput!) {
  deleteBotForMeeting(input: $input) {
    success
    botsDeleted
    errors
  }
}
"""

GET_MEETING_TRANSCRIPT_QUERY = """
query MeetingTranscript($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    transcripts {
      meetingId botId createdAt participantNames raw text
    }
  }
}
"""

SEARCH_TRANSCRIPTS_QUERY = """
query SearchTranscripts($input: SearchTranscriptsInput!) {
  searchTranscripts(input: $input) {
    results {
      meetingId
      meetingName
      botId
      timestamp
      snippet
      participantNames
    }
    total
  }
}
"""

AVAILABILITY_SEARCH_QUERY = """
query AvailabilitySearch($input: SynclyMeetingSearchInput!) {
  searchSynclyMeetings(input: $input) {
    data { startDateTime endDateTime }
    pagination { total }
  }
}
"""


def _transcript_summary_error_result(
    meeting_id: str,
    *,
    reason: str,
    error_message: str | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"meeting_uuid": meeting_id, "reason": reason}
    if error_message is not None:
        result["error_message"] = error_message
    return result


async def _summarize_transcript_result_or_reason(
    meeting_id: str,
    *,
    mode: TranscriptSummaryMode = "legacy",
    force: bool,
    transcript_uuid: str | None = None,
    requested_sections: list[SummarySection] | None = None,
    additional_instructions: str | None = None,
    llm_config: LLMGenerationConfig | None = None,
    meeting_context: ConfiguredMeetingContext | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Run transcript summarization and map its failures to reason-shaped dicts.

    Backs ``get_transcript_summary`` with a stable reason contract
    (meeting_not_found, no_transcript, transcript_pending, generation_failed)
    instead of leaking the underlying exceptions.
    """
    from tools.meetings.transcript_summary import (
        NoTranscriptError,
        TranscriptNotFoundError,
        TranscriptPendingError,
        TranscriptSummaryExecutionError,
        TranscriptSummaryValidationError,
        summarize_transcript,
    )

    options = {
        "mode": mode,
        "force": force,
        "transcript_uuid": transcript_uuid,
        "requested_sections": requested_sections,
        "additional_instructions": additional_instructions,
        "llm_config": llm_config,
        "meeting_context": meeting_context,
        "persist": persist,
    }
    if mode == "configured":
        return await summarize_transcript(meeting_id, **options)
    if mode != "legacy":
        raise ValueError("mode must be 'legacy' or 'configured'")
    if (
        any(
            value is not None
            for value in (transcript_uuid, requested_sections, additional_instructions, llm_config, meeting_context)
        )
        or not persist
    ):
        raise ValueError("configured transcript-summary arguments require mode='configured'")

    try:
        return await summarize_transcript(meeting_id, force=force)
    except TranscriptNotFoundError:
        return _transcript_summary_error_result(
            meeting_id,
            reason="meeting_not_found",
        )
    except NoTranscriptError:
        return _transcript_summary_error_result(
            meeting_id,
            reason="no_transcript",
        )
    except TranscriptPendingError:
        return _transcript_summary_error_result(
            meeting_id,
            reason="transcript_pending",
        )
    except (TranscriptSummaryValidationError, TranscriptSummaryExecutionError) as exc:
        error_message = redact_text(str(exc)).strip() or "Transcript summary generation failed."
        logger.warning(f"Transcript summary generation failed for meeting {meeting_id}: {error_message}")
        return _transcript_summary_error_result(
            meeting_id,
            reason="generation_failed",
            error_message=error_message,
        )


# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    name="search_meetings",
    cache="always",
    label="Search Meetings",
    description=(
        "Search meetings by date range, name, account, or attendee. "
        "Calendar-wide searches default to the current user's calendar; pass rep_ids=['all'] for global. "
        "Pass record_id (Syncly account ID) to filter by account. "
        "Use meeting_uuids or attendee/status filters when you need full attendee RSVP details."
    ),
    tags=["meetings", "search", "filter", "graphql"],
    group="Meetings",
    icon="magnifying_glass",
    timeline_source="meetings",
)
async def search_meetings(
    meeting_uuids: MeetingUuidList | None = None,
    name: str | None = None,
    record_id: str | None = None,
    start_date_time: str | None = None,
    end_date_time: str | None = None,
    attendee_email: EmailAddress | None = None,
    external_only: bool | None = None,
    internal_only: bool | None = None,
    full_day: bool | None = None,
    rep_ids: list[str] | None = None,
    response_status: ResponseStatus | None = None,
    limit: MeetingSearchLimit = 25,
) -> dict[str, Any]:
    """
    Search meetings with flexible filters. Also accepts meeting_uuids for direct lookup.

    Args:
        meeting_uuids: Look up specific meetings by UUID with full attendee details. Bypasses date-range scoping.
        name: Filter by meeting name (contains match).
        record_id: Syncly account ID to filter meetings to a single account.
        start_date_time: Range start in ISO 8601. Omit both start/end to search all time.
        end_date_time: Range end in ISO 8601. Omit both start/end to search all time.
        attendee_email: Filter to meetings where this email is an attendee. Fetches full attendee details.
        external_only: Only meetings with external attendees. Cannot combine with internal_only.
        internal_only: Only internal-only meetings. Cannot combine with external_only.
        full_day: true for full-day events only, false for timed events only.
        rep_ids: Filter to meetings where these reps are attendees. Pass ["self"] for the current user or ["all"]
            for the global meeting set. When omitted for calendar-wide searches, defaults to ["self"].
        response_status: Filter by attendee calendar response. Combine with attendee_email for one attendee's RSVP.
        limit: Max meetings to return.
    """
    tool_name = "search_meetings"
    limit = validate_integer_range(limit, field_name="limit", minimum=1, maximum=100, tool_name=tool_name)

    if external_only and internal_only:
        raise ToolError("external_only and internal_only cannot both be true.", tool_name=tool_name)

    if start_date_time is not None:
        require_iso_datetime_tz(start_date_time, field_name="start_date_time", tool_name=tool_name)
    if end_date_time is not None:
        require_iso_datetime_tz(end_date_time, field_name="end_date_time", tool_name=tool_name)
    if start_date_time is not None and end_date_time is not None:
        _validate_time_range(start_date_time, end_date_time, tool_name=tool_name)

    attendee_email = (
        _validate_email_address(attendee_email, field_name="attendee_email", tool_name=tool_name)
        if attendee_email is not None
        else None
    )

    if name is not None:
        name = validate_exact_string(name, field_name="name", tool_name=tool_name)
    if record_id is not None:
        record_id = validate_exact_string(record_id, field_name="record_id", tool_name=tool_name)

    # Direct UUID lookup → fetch full details via meeting(uuid)
    if meeting_uuids is not None:
        return await _fetch_meetings_by_uuid(
            _validate_meeting_uuid_list(meeting_uuids, tool_name=tool_name),
            attendee_email=attendee_email,
            external_only=external_only,
            internal_only=internal_only,
            response_status=response_status,
        )

    validated_rep_ids = _validate_calendar_rep_ids(rep_ids, tool_name=tool_name)

    # Build searchSynclyMeetings input
    search_input: dict[str, Any] = {"limit": limit}

    if name is not None:
        search_input["query"] = name
    if record_id is not None:
        search_input["accountId"] = record_id
    if validated_rep_ids is not None:
        if validated_rep_ids:
            search_input["attendeeUserIds"] = validated_rep_ids
    elif record_id is None:
        _require_current_human_subject_for_calendar(tool_name=tool_name)
        search_input["attendeeUserIds"] = [SELF_REP_ID]

    if response_status == "accepted" and attendee_email is None:
        accepted_by_user_ids = search_input.get("attendeeUserIds")
        if accepted_by_user_ids:
            search_input["acceptedByUserIds"] = accepted_by_user_ids

    es_filters: list[dict[str, Any]] = []
    if start_date_time is not None:
        es_filters.append({"range": {"startDateTime": {"gte": start_date_time}}})
    if end_date_time is not None:
        es_filters.append({"range": {"startDateTime": {"lte": end_date_time}}})
    if full_day is not None:
        es_filters.append({"term": {"isFullDay": full_day}})
    if es_filters:
        search_input["filters"] = es_filters

    search_input["sorting"] = {"field": "startDateTime", "order": "asc"}

    # Attendee-based filters need full meeting details before the client-side filter can run.
    needs_detail = any(
        v is not None
        for v in (
            attendee_email,
            external_only,
            internal_only,
            response_status,
        )
    )

    if needs_detail:
        return await _search_meetings_with_detail_filters(
            search_input=search_input,
            limit=limit,
            attendee_email=attendee_email,
            external_only=external_only,
            internal_only=internal_only,
            response_status=response_status,
            tool_name=tool_name,
        )

    data = await execute_graphql(
        "SearchSynclyMeetings",
        SEARCH_MEETINGS_QUERY,
        {"input": search_input},
        tool_name=tool_name,
    )
    payload = data.get("searchSynclyMeetings", {}) if isinstance(data, dict) else {}
    raw = [row for row in (payload.get("data") or []) if isinstance(row, dict)]

    if not raw:
        return {"count": 0, "total": 0, "limit": limit, "meetings": []}

    formatted = [_format_meeting(m) for m in raw]
    total = _pagination_total(payload)
    return {
        "count": len(formatted),
        "total": total if isinstance(total, int) else len(formatted),
        "limit": limit,
        "meetings": formatted,
    }


@depends_on_client("graphql")
@tool(
    name="check_availability",
    label="Check Availability",
    description=(
        "Check the user's calendar availability for a date range. "
        "Returns free time slots with durations. Use when the user asks "
        "about availability, free time, or when finding open slots to schedule."
    ),
    tags=["meetings", "calendar", "availability", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def check_availability(
    start_date_time: str,
    end_date_time: str,
    min_duration_minutes: AvailabilityDurationMinutes = 30,
) -> dict[str, Any]:
    """
    Check calendar availability and return free time slots.

    Args:
        start_date_time: Range start in ISO 8601.
        end_date_time: Range end in ISO 8601.
        min_duration_minutes: Minimum slot duration in minutes.
    """
    tool_name = "check_availability"
    range_start, range_end = _validate_time_range(
        start_date_time,
        end_date_time,
        tool_name=tool_name,
        max_days=MAX_AVAILABILITY_RANGE_DAYS,
    )
    min_duration_minutes = validate_integer_range(
        min_duration_minutes,
        field_name="min_duration_minutes",
        minimum=1,
        maximum=480,
        tool_name=tool_name,
    )

    search_input: dict[str, Any] = {
        "attendeeUserIds": [SELF_REP_ID],
        "filters": [
            {"range": {"startDateTime": {"lte": end_date_time}}},
            {"range": {"endDateTime": {"gte": start_date_time}}},
        ],
        "sorting": {"field": "startDateTime", "order": "asc"},
        "limit": 200,
    }
    _require_current_human_subject_for_calendar(tool_name=tool_name)
    data = await execute_graphql(
        "AvailabilitySearch",
        AVAILABILITY_SEARCH_QUERY,
        {"input": search_input},
        tool_name=tool_name,
    )
    payload = data.get("searchSynclyMeetings", {}) if isinstance(data, dict) else {}
    events = [event for event in (payload.get("data") or []) if isinstance(event, dict)]
    total_events = _pagination_total(payload)
    if total_events is not None and total_events > len(events):
        raise ToolError(
            "Availability range has too many busy events to compute safely. Narrow the date range and try again.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    intervals: list[tuple[datetime, datetime]] = []
    for event in events:
        event_start_raw = event.get("startDateTime")
        event_end_raw = event.get("endDateTime")
        if not isinstance(event_start_raw, str) or not isinstance(event_end_raw, str):
            continue
        event_start = _parse_optional_iso_datetime(event_start_raw)
        event_end = _parse_optional_iso_datetime(event_end_raw)
        if event_start is None or event_end is None:
            continue
        if event_end <= range_start or event_start >= range_end:
            continue
        busy_start = max(event_start, range_start)
        busy_end = min(event_end, range_end)
        if busy_end <= busy_start:
            continue
        intervals.append((busy_start, busy_end))

    intervals.sort(key=lambda interval: interval[0])

    merged: list[tuple[datetime, datetime]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    min_delta = timedelta(minutes=min_duration_minutes)
    free_slots: list[dict[str, Any]] = []
    cursor = range_start

    for busy_start, busy_end in merged:
        if busy_start > cursor and (busy_start - cursor) >= min_delta:
            free_slots.append(
                {
                    "start": cursor.isoformat(),
                    "end": busy_start.isoformat(),
                    "duration_min": int((busy_start - cursor).total_seconds() / 60),
                }
            )
        cursor = max(cursor, busy_end)

    if cursor < range_end and (range_end - cursor) >= min_delta:
        free_slots.append(
            {
                "start": cursor.isoformat(),
                "end": range_end.isoformat(),
                "duration_min": int((range_end - cursor).total_seconds() / 60),
            }
        )

    return {
        "range": {"start": start_date_time, "end": end_date_time},
        "total_free_slots": len(free_slots),
        "total_free_minutes": sum(s["duration_min"] for s in free_slots),
        "free_slots": free_slots,
    }


@depends_on_client("graphql")
@tool(
    name="create_meeting",
    label="Create Meeting",
    description=(
        "Create a meeting in the user's connected calendar. Auto-detects the calendar provider. "
        "Pass attendees as attendee_emails. Auto-creates a video meeting link by default. "
        "Returns {meeting: {uuid, name, startDateTime, meetingLink, ...}}."
    ),
    tags=["meetings", "calendar", "create", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def create_meeting(
    name: str,
    start_date_time: str,
    end_date_time: str,
    timezone: str | None = None,
    description: str | None = None,
    meeting_goal: str | None = None,
    meeting_link: str | None = None,
    recurrence: dict[str, Any] | None = None,
    purpose_uuid: str | None = None,
    attendee_emails: AttendeeEmailList | None = None,
    send_updates: SendUpdates | None = None,
    create_meet_link: bool = True,
    attachments: MeetingAttachmentList | None = None,
) -> dict[str, Any]:
    """
    Create a meeting in the user's connected calendar.

    Args:
        name: Meeting title.
        start_date_time: Start in ISO 8601.
        end_date_time: End in ISO 8601.
        timezone: IANA timezone (e.g. America/New_York).
        description: Meeting description/body.
        meeting_goal: Meeting goal text.
        meeting_link: Explicit meeting URL. Overrides auto-created meeting link.
        recurrence: Recurrence payload (e.g. {"freq": "WEEKLY", "interval": 1}).
        purpose_uuid: Purpose UUID. Get available values from the meeting_purposes tool.
        attendee_emails: Attendee email addresses. These users will receive calendar invitations.
        send_updates: Who receives email notifications about this event.
        create_meet_link: Auto-create a video meeting link for the event.
        attachments: List of ``{file_id, name}`` dicts. When provided, the
            corresponding files are attached to the calendar event (Google Drive
            links for Google Calendar; inline attachments for Outlook).
    """
    tool_name = "create_meeting"
    name = validate_non_empty_string(name, field_name="name", tool_name=tool_name)
    _validate_time_range(start_date_time, end_date_time, tool_name=tool_name)
    attendee_emails = _validate_email_list(attendee_emails, field_name="attendee_emails", tool_name=tool_name)

    input_payload: dict[str, Any] = {
        "name": name,
        "startDateTime": start_date_time,
        "endDateTime": end_date_time,
        "createMeetLink": create_meet_link,
        "source": "syncly",
        "isRecurring": recurrence is not None,
    }
    if timezone is not None:
        input_payload["timezone"] = timezone
    if description is not None:
        input_payload["description"] = description
    if meeting_goal is not None:
        input_payload["meetingGoal"] = meeting_goal
    if meeting_link is not None:
        input_payload["meetingLink"] = meeting_link
    if recurrence is not None:
        input_payload["recurrence"] = recurrence
    if purpose_uuid is not None:
        input_payload["purposeUuid"] = purpose_uuid
    if attendee_emails is not None:
        input_payload["attendeeEmails"] = attendee_emails
    if send_updates is not None:
        input_payload["sendUpdates"] = send_updates
    attachment_payload = _calendar_attachments_payload(attachments, tool_name=tool_name)
    if attachment_payload is not None:
        input_payload["attachments"] = attachment_payload

    data = await execute_graphql(
        "NewMeeting",
        CREATE_MEETING_MUTATION,
        {"input": input_payload},
        tool_name=tool_name,
    )
    result = extract_graphql_payload(data, "newMeeting", tool_name=tool_name)
    meeting = result.get("meeting") if isinstance(result, dict) else None
    if not meeting:
        raise ToolError(
            "Calendar create did not return a meeting. The meeting was not confirmed as created.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="GRAPHQL_ERROR",
        )
    effective_send_updates = send_updates or DEFAULT_CREATE_MEETING_SEND_UPDATES
    return {
        "meeting": _format_meeting(meeting),
        "attendeeEmails": attendee_emails or [],
        "sendUpdates": effective_send_updates,
        "sendUpdatesSource": "explicit" if send_updates is not None else "server_default",
    }


@depends_on_client("graphql")
@tool(
    name="update_meeting",
    label="Update Meeting",
    description=(
        "Update an existing calendar meeting (title, time, description, attendees). "
        "For recurring events, set scope to INSTANCE or SERIES. "
        "Use add_attendee_emails/remove_attendee_emails to modify attendees without replacing the full list. "
        "Returns {success, meeting: {uuid, name, ...}}."
    ),
    tags=["meetings", "calendar", "update", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def update_meeting(
    meeting_uuid: str,
    scope: CalendarUpdateScope | None = None,
    send_updates: SendUpdates | None = None,
    name: str | None = None,
    description: str | None = None,
    timezone: str | None = None,
    start_date_time: str | None = None,
    end_date_time: str | None = None,
    attendee_emails: AttendeeEmailList | None = None,
    add_attendee_emails: AttendeeEmailList | None = None,
    remove_attendee_emails: AttendeeEmailList | None = None,
) -> dict[str, Any]:
    """
    Update a calendar meeting.

    Args:
        meeting_uuid: UUID of the meeting to update.
        scope: For recurring events: update one instance or the whole series.
        send_updates: Email notification mode.
        name: New meeting title.
        description: New description.
        timezone: IANA timezone.
        start_date_time: New start in ISO 8601.
        end_date_time: New end in ISO 8601.
        attendee_emails: Replace all attendees with this list. Prefer add_attendee_emails/remove_attendee_emails.
        add_attendee_emails: Email addresses to add to the existing attendee list.
        remove_attendee_emails: Email addresses to remove from the existing attendee list.
    """
    tool_name = "update_meeting"
    meeting_uuid = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)
    if name is not None:
        name = validate_non_empty_string(name, field_name="name", tool_name=tool_name)
    if start_date_time is not None:
        require_iso_datetime_tz(start_date_time, field_name="start_date_time", tool_name=tool_name)
    if end_date_time is not None:
        require_iso_datetime_tz(end_date_time, field_name="end_date_time", tool_name=tool_name)
    if start_date_time is not None and end_date_time is not None:
        _validate_time_range(start_date_time, end_date_time, tool_name=tool_name)

    # Resolve add/remove into a full attendee list by fetching current attendees.
    resolved_attendees = _validate_email_list(
        attendee_emails,
        field_name="attendee_emails",
        tool_name=tool_name,
        empty_message=(
            "attendee_emails must include at least one email address. "
            "Use add_attendee_emails/remove_attendee_emails to modify attendees without replacing the full list."
        ),
    )
    if add_attendee_emails is not None or remove_attendee_emails is not None:
        if attendee_emails is not None:
            raise ToolError(
                "Cannot use attendee_emails with add_attendee_emails/remove_attendee_emails. Use one or the other.",
                tool_name=tool_name,
            )
        emails_to_add = _validate_email_list(add_attendee_emails, field_name="add_attendee_emails", tool_name=tool_name)
        emails_to_remove = _validate_email_list(
            remove_attendee_emails, field_name="remove_attendee_emails", tool_name=tool_name
        )
        meeting_detail = await _fetch_meeting_for_update(meeting_uuid)
        if not meeting_detail:
            raise ToolError(f"Meeting {meeting_uuid} not found", tool_name=tool_name)

        current_by_address = {
            email.lower(): email
            for attendee in meeting_detail.get("attendees") or []
            if isinstance(attendee, dict)
            and isinstance(email := attendee.get("email"), str)
            and EMAIL_RE.fullmatch(email)
        }
        if emails_to_add:
            for email in emails_to_add:
                current_by_address.setdefault(email.lower(), email)
        if emails_to_remove:
            for email in emails_to_remove:
                current_by_address.pop(email.lower(), None)
        resolved_attendees = sorted(current_by_address.values(), key=str.lower)

    input_payload: dict[str, Any] = {"meetingUuid": meeting_uuid}
    if scope is not None:
        input_payload["scope"] = scope
    if send_updates is not None:
        input_payload["sendUpdates"] = send_updates
    if name is not None:
        input_payload["name"] = name
    if description is not None:
        input_payload["description"] = description
    if timezone is not None:
        input_payload["timezone"] = timezone
    if start_date_time is not None:
        input_payload["startDateTime"] = start_date_time
    if end_date_time is not None:
        input_payload["endDateTime"] = end_date_time
    if resolved_attendees is not None:
        input_payload["attendeeEmails"] = resolved_attendees

    data = await execute_graphql(
        "UpdateMeeting",
        UPDATE_MEETING_MUTATION,
        {"input": input_payload},
        tool_name=tool_name,
    )
    result = extract_graphql_payload(data, "updateMeeting", tool_name=tool_name)
    meeting = result.get("meeting") if isinstance(result, dict) else None
    return {
        "success": result.get("success", False),
        "meeting": _format_meeting(meeting) if meeting else None,
        **({"errors": result["errors"]} if result.get("errors") else {}),
    }


@depends_on_client("graphql")
@tool(
    name="delete_meeting",
    label="Delete Meeting",
    description=(
        "Delete (cancel) a calendar meeting. For recurring events, set scope to INSTANCE or SERIES. Returns {success}."
    ),
    tags=["meetings", "calendar", "delete", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def delete_meeting(
    meeting_uuid: str,
    scope: CalendarUpdateScope | None = None,
    send_updates: SendUpdates | None = None,
) -> dict[str, Any]:
    """
    Delete a calendar meeting.

    Args:
        meeting_uuid: UUID of the meeting to delete.
        scope: For recurring events: delete one instance or the whole series.
        send_updates: Email notification mode.
    """
    tool_name = "delete_meeting"
    meeting_uuid = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)
    input_payload: dict[str, Any] = {"meetingUuid": meeting_uuid}
    if scope is not None:
        input_payload["scope"] = scope
    if send_updates is not None:
        input_payload["sendUpdates"] = send_updates

    data = await execute_graphql(
        "DeleteMeeting",
        DELETE_MEETING_MUTATION,
        {"input": input_payload},
        tool_name=tool_name,
    )
    result = extract_graphql_payload(data, "deleteMeeting", tool_name=tool_name)
    return {
        "success": result.get("success", False),
        "deletedCount": result.get("deletedMeetingsCount", 0),
        **({"errors": result["errors"]} if result.get("errors") else {}),
    }


@depends_on_client("graphql")
@tool(
    name="get_transcript",
    label="Get Meeting Transcript",
    description=(
        "Get bounded transcript text for a meeting. Returns up to the first 40,000 characters "
        "with speaker labels, participant names, and truncation metadata. Use get_transcript_summary "
        "when you need a concise overview with action items."
    ),
    tags=["meetings", "recall", "transcript", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def get_transcript(meeting_uuid: str) -> dict[str, Any]:
    """
    Get meeting transcript text with speaker labels, bounded for chat context.

    Args:
        meeting_uuid: UUID of the meeting.
    """
    tool_name = "get_transcript"
    meeting_uuid = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)

    data = await execute_graphql(
        "MeetingTranscript",
        GET_MEETING_TRANSCRIPT_QUERY,
        {"uuid": meeting_uuid},
        tool_name=tool_name,
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not meeting:
        raise ToolError(f"Meeting {meeting_uuid} not found.", tool_name=tool_name)
    transcripts = meeting.get("transcripts") or []
    if not transcripts:
        return {
            "meeting_id": meeting_uuid,
            "text": "",
            "participants": [],
            "text_char_count": 0,
            "text_truncated": False,
        }
    text = extract_transcript_text(transcripts) or ""
    text_char_count = len(text)
    text_truncated = text_char_count > MAX_TRANSCRIPT_TEXT_CHARS
    if text_truncated:
        text = text[:MAX_TRANSCRIPT_TEXT_CHARS]

    participant_names: list[str] = []
    for t in transcripts:
        for p in t.get("participantNames") or []:
            if p not in participant_names:
                participant_names.append(p)

    users = await fetch_users()
    resolved, _, _ = match_users_by_name(participant_names, users)
    resolved_map = {r["input"].lower(): r for r in resolved}

    participants = []
    for name in participant_names:
        match = resolved_map.get(name.lower())
        if match:
            participants.append(
                {
                    "name": name,
                    "userId": match["userId"],
                    "email": match["email"],
                }
            )
        else:
            participants.append({"name": name})

    return {
        "meeting_id": meeting_uuid,
        "text": text,
        "participants": participants,
        "text_char_count": text_char_count,
        "text_truncated": text_truncated,
        "text_char_limit": MAX_TRANSCRIPT_TEXT_CHARS,
    }


@depends_on_client("graphql")
@tool(
    name="manage_recording_bot",
    label="Manage Recording Bot",
    description=(
        "Schedule or remove a Recall recording bot for a meeting. "
        "action='schedule' to add a bot, action='remove' to cancel it."
    ),
    tags=["meetings", "recall", "bot", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def manage_recording_bot(
    meeting_uuid: str,
    action: BotAction,
    for_all_future_instances: bool = False,
) -> dict[str, Any]:
    """
    Schedule or remove a recording bot for a meeting.

    Args:
        meeting_uuid: UUID of the meeting.
        action: 'schedule' to add a bot, 'remove' to cancel it.
        for_all_future_instances: Apply to future recurring instances too (default: false).
    """
    tool_name = "manage_recording_bot"
    meeting_uuid = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)
    if action not in ("schedule", "remove"):
        raise ToolError(
            "action must be 'schedule' or 'remove'.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    if action == "schedule":
        return await execute_graphql(
            "ScheduleBotForMeeting",
            SCHEDULE_BOT_FOR_MEETING_MUTATION,
            {"input": {"meetingUuid": meeting_uuid, "forAllFutureInstances": for_all_future_instances}},
            tool_name=tool_name,
        )
    return await execute_graphql(
        "DeleteBotForMeeting",
        DELETE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meeting_uuid, "forAllFutureInstances": for_all_future_instances}},
        tool_name=tool_name,
    )


@depends_on_client("graphql")
@tool(
    name="meeting_purposes",
    label="List Meeting Purposes",
    description=(
        "List all meeting purpose options from the meeting_purpose custom field. "
        "Returns {count, purposes: [{uuid, name, color}]}."
    ),
    tags=["meetings", "purpose", "lookup", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def meeting_purposes() -> dict[str, Any]:
    """List available meeting purposes for the current tenant."""
    _, options = await _get_meeting_purpose_field_mapping(tool_name="meeting_purposes")
    purposes = [
        {
            "uuid": opt["value"],
            "name": opt["label"],
            "color": opt.get("color"),
            "keywords": [],
        }
        for opt in options
    ]
    return {"count": len(purposes), "purposes": purposes}


@depends_on_client("graphql")
@tool(
    name="edit_meeting_purpose",
    label="Edit Meeting Purpose",
    description=("Change a meeting's purpose/category. Accepts purpose_name (e.g. 'Demo') or purpose_uuid directly."),
    tags=["meetings", "purpose", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def edit_meeting_purpose(
    meeting_uuid: str,
    purpose_name: str | None = None,
    purpose_uuid: str | None = None,
) -> dict[str, Any]:
    """
    Change the purpose of a meeting.

    Args:
        meeting_uuid: Meeting UUID.
        purpose_name: Purpose name (e.g. "Demo"). Resolved automatically. Provide purpose_name or purpose_uuid.
        purpose_uuid: Purpose UUID. Provide purpose_name or purpose_uuid.
    """
    tool_name = "edit_meeting_purpose"
    meeting_uuid = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)
    if purpose_name is not None and purpose_uuid is not None:
        raise ToolError("Provide purpose_name or purpose_uuid, not both.", tool_name=tool_name)

    field_uuid, options = await _get_meeting_purpose_field_mapping(tool_name=tool_name)
    purpose = _resolve_meeting_purpose_value(
        purpose_name=purpose_name,
        purpose_uuid=purpose_uuid,
        options=options,
        tool_name=tool_name,
    )

    data = await execute_graphql(
        "UpsertFieldObjectValue",
        UPSERT_FIELD_OBJECT_VALUE_MUTATION,
        {
            "input": {
                "fieldUuid": field_uuid,
                "objectType": "meetings",
                "objectUuid": meeting_uuid,
                "value": purpose["value"],
            }
        },
        tool_name=tool_name,
    )
    payload = data.get("upsertFieldObjectValue", {}) if isinstance(data, dict) else {}
    if not isinstance(payload, dict) or not payload.get("success"):
        raise ToolError(
            "Failed to set meeting purpose via upsertFieldObjectValue",
            tool_name=tool_name,
        )

    return {
        "success": True,
        "meeting": {
            "uuid": meeting_uuid,
            "purpose": {
                "uuid": purpose["value"],
                "name": purpose["label"],
                "color": purpose.get("color"),
            },
        },
    }


# ---------- Meeting Note Query ----------

GET_MEETING_NOTE_QUERY = """
query GetMeetingNote($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    name
    note {
      uuid
      name
      body
      createdBy { userId firstName lastName email }
      updatedBy { userId firstName lastName email }
      createdAt
      updatedAt
    }
  }
}
"""


@depends_on_client("graphql")
@tool(
    name="get_meeting_note",
    label="Get Meeting Note",
    description=(
        "Get the note for a meeting. Returns the note body and metadata, or indicates no note exists for the meeting."
    ),
    tags=["meetings", "notes", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def get_meeting_note(meeting_uuid: str) -> dict[str, Any]:
    """
    Get the note attached to a meeting.

    Args:
        meeting_uuid: UUID of the meeting to get the note for.
    """
    tool_name = "get_meeting_note"
    meeting_uuid = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)

    data = await execute_graphql(
        "GetMeetingNote",
        GET_MEETING_NOTE_QUERY,
        {"uuid": meeting_uuid},
        tool_name=tool_name,
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not isinstance(meeting, dict):
        raise ToolError(
            f"Meeting not found: {meeting_uuid}",
            tool_name=tool_name,
            is_retryable=False,
            error_type="NOT_FOUND",
        )

    note = meeting.get("note")
    if not note:
        return {
            "meeting_uuid": meeting["uuid"],
            "meeting_name": meeting.get("name"),
            "has_note": False,
        }

    return {
        "meeting_uuid": meeting["uuid"],
        "meeting_name": meeting.get("name"),
        "has_note": True,
        "note": {
            "uuid": note["uuid"],
            "name": note.get("name"),
            "body": note.get("body"),
            "created_by": note.get("createdBy"),
            "updated_by": note.get("updatedBy"),
            "created_at": note.get("createdAt"),
            "updated_at": note.get("updatedAt"),
        },
    }


@depends_on_client("graphql")
@tool(
    name="get_transcript_summary",
    label="Get Transcript Summary",
    description=(
        "Get an LLM-generated summary of a meeting's transcript with action items and risks. "
        "Legacy mode generates and caches the summary on first call; subsequent calls return the cached "
        "version instantly. Configured mode requires an exact transcript UUID and bypasses the cache. "
        "Set force=true only in legacy mode to regenerate from the transcript. "
        "Returns a reason field when the summary cannot be produced: meeting_not_found, "
        "no_transcript (no recording bot), transcript_pending (still processing), "
        "or generation_failed."
    ),
    tags=["meetings", "transcript", "summary", "graphql"],
    group="Meetings",
    icon="calendar_days",
    timeline_source="meetings",
)
async def get_transcript_summary(
    meeting_uuid: str,
    force: bool = False,
    mode: TranscriptSummaryMode = "legacy",
    transcript_uuid: str | None = None,
    requested_sections: list[SummarySection] | None = None,
    additional_instructions: str | None = None,
    llm_config: LLMGenerationConfig | None = None,
    meeting_context: ConfiguredMeetingContext | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """
    Get a structured summary of a meeting transcript.

    Returns summary text, action items (with owners), and risks/blockers.
    Generates the summary on first call and persists it on the meeting for reuse.

    Args:
        meeting_uuid: UUID of the meeting to summarize.
        force: Regenerate the summary from the transcript even if a cached summary exists.
        mode: Legacy cache-aware behavior or configured exact-transcript generation.
        transcript_uuid: Exact internal Core transcript-row UUID for configured workflows.
        requested_sections: Any non-empty combination of summary, action_items, and risks.
        additional_instructions: User guidance applied to every requested section.
        llm_config: Optional validated generation overrides. response_format is tool-owned.
        meeting_context: Exact linked account/contact and provider transcript context supplied by Core.
        persist: Save requested sections to Core when true.
    """
    tool_name = "get_transcript_summary"
    meeting_id = validate_exact_string(meeting_uuid, field_name="meeting_uuid", tool_name=tool_name)
    return await _summarize_transcript_result_or_reason(
        meeting_id,
        mode=mode,
        force=force,
        transcript_uuid=transcript_uuid,
        requested_sections=requested_sections,
        additional_instructions=additional_instructions,
        llm_config=llm_config,
        meeting_context=meeting_context,
        persist=persist,
    )


@depends_on_client("graphql")
@tool(
    name="search_transcripts",
    label="Search Transcripts",
    description=(
        "Search meeting transcripts by keyword. Returns matching snippets with meeting info. "
        "Use this to find what was discussed in past meetings (e.g. 'what did they say about pricing')."
    ),
    tags=["meetings", "transcripts", "search", "graphql"],
    group="Meetings",
    icon="calendar_days",
    timeline_source="meetings",
)
async def search_transcripts(
    query: str,
    limit: TranscriptSearchLimit = 10,
    days: TranscriptSearchDays = 90,
) -> dict[str, Any]:
    """
    Search meeting transcript text by keyword.

    Args:
        query: Keywords to search for in transcript text.
        limit: Max results to return (default 10).
        days: Only search transcripts from the last N days (default 90).
    """
    tool_name = "search_transcripts"
    query = validate_non_empty_string(query, field_name="query", tool_name=tool_name)
    limit = validate_integer_range(limit, field_name="limit", minimum=1, maximum=50, tool_name=tool_name)
    days = validate_integer_range(days, field_name="days", minimum=1, maximum=365, tool_name=tool_name)

    variables = {
        "input": {
            "query": query,
            "limit": limit,
            "days": days,
        }
    }

    data = await execute_graphql(
        "SearchTranscripts",
        SEARCH_TRANSCRIPTS_QUERY,
        variables,
        tool_name=tool_name,
    )
    payload = extract_graphql_payload(data, "searchTranscripts", tool_name=tool_name)
    results = payload.get("results", [])

    return {
        "results": [
            {
                "meeting_id": r.get("meetingId"),
                "meeting_name": r.get("meetingName"),
                "timestamp": r.get("timestamp"),
                "snippet": r.get("snippet"),
                "participants": r.get("participantNames", []),
            }
            for r in results
            if isinstance(r, dict)
        ],
        "total": payload.get("total", 0),
    }
