"""Core eval-environment mocks for the meeting tools.

The meeting tools (``search_meetings``, ``get_meeting``, ``read_meeting_transcript``, ``search_availability``,
``create_meeting``, ``update_meeting``, ``cancel_meeting``, ``set_meeting_recording``, ``set_meeting_purpose``) ship
in the Syncly extension. These interactions answer them by exact tool name with their result shapes: the
``content_trust`` envelope, rows sorted and paged as the live search returns them, meeting records with attendees,
notes and persisted summaries, transcript windows and in-transcript matches, free slots cut to the asked window, and
the typed errors the writes refuse with. Every meeting id handed out is the meeting key's canonical UUID.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from framework.evals.eval_accounts import eval_account_key_to_uuid
from framework.evals.reference import CORE_EVAL_REFERENCE_DATETIME, CORE_EVAL_TIMEZONE
from scripts.eval.email_catalog_objects import escape_untrusted

ReadInteraction = Callable[..., dict[str, Any]]

CONTENT_TRUST = "untrusted_external"
VISIBILITY = "tenant_wide"
TIMEZONE = CORE_EVAL_TIMEZONE
SEARCH_DEFAULT_LIMIT = 10
MAX_EXTERNAL_ON_ROW = 4
SUMMARY_EXCERPT_CHARS = 400
MAX_OPEN_ACTION_ITEMS = 3
TRANSCRIPT_WINDOW_CHARS = 12000
MAX_TRANSCRIPT_MATCHES = 8
AVAILABILITY_DEFAULT_SLOTS = 8
AVAILABILITY_DEFAULT_MINUTES = 30
RECENT_MEETINGS = 2
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# A search argument that names who or what the meetings are about; without one the search covers the user's calendar.
_SEARCH_ANCHORS = ("query", "transcript_query", "account_ids", "participant_emails", "user_ids")


def meeting_uuid(key: str) -> str:
    """The UUID the environment hands out for a meeting key."""
    return eval_account_key_to_uuid(key)


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _envelope(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content_trust": CONTENT_TRUST, **escape_untrusted({"visibility": VISIBILITY, **payload})}


class _Calendar:
    """Every meeting in the environment with the people, accounts, and series it involves."""

    def __init__(self, meeting_objects: dict[str, Any], email_objects: dict[str, Any], record_objects: dict[str, Any]):
        catalog = email_objects["catalog"]
        self.me: str = catalog["me"]
        self.users: dict[str, dict[str, str]] = catalog["users"]
        self.me_email = self.users[self.me]["email"]
        self.user_ids_by_email = {user["email"]: user_id for user_id, user in self.users.items()}
        self.accounts: dict[str, Any] = record_objects["accounts"]
        self.contacts_by_email = {
            contact["email"].lower(): contact for contact in record_objects["contacts"].values() if contact.get("email")
        }
        self.purposes: list[str] = meeting_objects["purposes"]
        self.working_hours: dict[str, Any] = meeting_objects["working_hours"]
        self.horizon: dict[str, str] = meeting_objects["availability_horizon"]
        self.new_meeting_key: str = meeting_objects["new_meeting_key"]
        self.meetings = sorted(
            (
                {"key": key, "uuid": meeting_uuid(key), **meeting}
                for key, meeting in meeting_objects["meetings"].items()
            ),
            key=lambda meeting: meeting["start"],
        )

    def is_internal(self, address: str) -> bool:
        return address in self.user_ids_by_email

    def attends(self, meeting: dict[str, Any], address: str) -> bool:
        return any(attendee["email"] == address for attendee in meeting["attendees"])

    def mine(self, meeting: dict[str, Any]) -> bool:
        return self.attends(meeting, self.me_email)

    def organizer_name(self, meeting: dict[str, Any]) -> str:
        name = self.users[meeting["organizer"]]["name"]
        return f"{name} (you)" if meeting["organizer"] == self.me else name

    def ended(self, meeting: dict[str, Any]) -> bool:
        return _at(meeting["end"]) <= CORE_EVAL_REFERENCE_DATETIME

    def upcoming(self, meeting: dict[str, Any]) -> bool:
        return _at(meeting["start"]) >= CORE_EVAL_REFERENCE_DATETIME

    def externals(self, meeting: dict[str, Any]) -> list[dict[str, Any]]:
        return [attendee for attendee in meeting["attendees"] if not self.is_internal(attendee["email"])]

    def account_ref(self, account_id: str) -> dict[str, str]:
        return {"account_id": eval_account_key_to_uuid(account_id), "name": self.accounts[account_id]["name"]}

    def person_account(self, address: str) -> dict[str, str] | None:
        contact = self.contacts_by_email.get(address.lower())
        if contact and contact.get("account_id"):
            return self.account_ref(contact["account_id"])
        domain = address.split("@")[-1]
        for meeting in self.meetings:
            if meeting.get("account_id") and any(
                attendee["email"].split("@")[-1] == domain for attendee in self.externals(meeting)
            ):
                return self.account_ref(meeting["account_id"])
        return None

    def series(self, meeting: dict[str, Any]) -> list[dict[str, Any]]:
        if not meeting.get("series_id"):
            return [meeting]
        return [other for other in self.meetings if other.get("series_id") == meeting["series_id"]]

    def remaining_occurrences(self, meeting: dict[str, Any]) -> int:
        return sum(1 for other in self.series(meeting) if other["start"] >= meeting["start"])


def _external_label(calendar: _Calendar, attendee: dict[str, Any]) -> dict[str, Any]:
    label: dict[str, Any] = {"name": attendee["name"], "email": attendee["email"]}
    if account := calendar.person_account(attendee["email"]):
        label["account"] = account["name"]
    return label


def _open_action_items(meeting: dict[str, Any]) -> list[dict[str, Any]]:
    summary = meeting.get("summary")
    return list(summary["action_items"]) if summary else []


def _search_row(calendar: _Calendar, meeting: dict[str, Any], *, include_summaries: bool) -> dict[str, Any]:
    externals = calendar.externals(meeting)
    row: dict[str, Any] = {
        "uuid": meeting["uuid"],
        "name": meeting["name"],
        "startDateTime": meeting["start"],
        "endDateTime": meeting["end"],
        "mine": calendar.mine(meeting),
    }
    if not row["mine"]:
        row["owner"] = calendar.users[meeting["organizer"]]["name"]
    row["organizer"] = calendar.organizer_name(meeting)
    if meeting.get("series_id"):
        row["series_id"] = meeting["series_id"]
    row["external"] = [_external_label(calendar, attendee) for attendee in externals[:MAX_EXTERNAL_ON_ROW]]
    if len(externals) > MAX_EXTERNAL_ON_ROW:
        row["external_more"] = len(externals) - MAX_EXTERNAL_ON_ROW
    row["internal_count"] = len(meeting["attendees"]) - len(externals)
    row["accounts"] = [calendar.account_ref(meeting["account_id"])] if meeting.get("account_id") else []
    if meeting.get("purpose"):
        row["purpose"] = meeting["purpose"]
    row["recording"] = meeting["recording"]
    row["has_note"] = bool(meeting.get("note"))
    row["has_summary"] = bool(meeting.get("summary"))
    if meeting.get("meeting_link") and not calendar.ended(meeting):
        row["meeting_link"] = meeting["meeting_link"]
    row["app_path"] = f"/meetings/{meeting['uuid']}"
    if include_summaries and calendar.ended(meeting):
        summary = meeting.get("summary")
        action_items = _open_action_items(meeting)
        row["summary_excerpt"] = summary["text"][:SUMMARY_EXCERPT_CHARS] if summary else None
        row["open_action_items"] = [item["title"] for item in action_items[:MAX_OPEN_ACTION_ITEMS]]
        row["action_items_total"] = len(action_items)
    return row


def _meeting_sets(calendar: _Calendar) -> dict[str, dict[str, list[str]]]:
    """For each search filter, the meetings each of its values selects."""

    def select(predicate: Callable[[dict[str, Any]], bool]) -> list[str]:
        return [meeting["uuid"] for meeting in calendar.meetings if predicate(meeting)]

    account_sets: dict[str, list[str]] = {}
    for account_id in calendar.accounts:
        selected = select(lambda meeting, account_id=account_id: meeting.get("account_id") == account_id)
        account_sets[account_id] = selected
        account_sets[eval_account_key_to_uuid(account_id)] = selected
    addresses = sorted({attendee["email"] for meeting in calendar.meetings for attendee in meeting["attendees"]})
    return {
        "transcript_query": {},
        "account_ids": account_sets,
        "participant_emails": {
            address: select(lambda meeting, address=address: calendar.attends(meeting, address))
            for address in addresses
        },
        "user_ids": {
            user_id: select(lambda meeting, address=user["email"]: calendar.attends(meeting, address))
            for user_id, user in calendar.users.items()
        },
        "audience": {
            "external": select(lambda meeting: bool(calendar.externals(meeting))),
            "internal": select(lambda meeting: not calendar.externals(meeting)),
        },
        "when": {
            "past": select(calendar.ended),
            "upcoming": select(calendar.upcoming),
            "any": select(lambda _meeting: True),
        },
        "purpose": {
            purpose: select(lambda meeting, purpose=purpose: meeting.get("purpose") == purpose)
            for purpose in calendar.purposes
        },
        "recording": {
            state: select(lambda meeting, state=state: meeting["recording"] == state)
            for state in ("none", "scheduled", "ready", "pending")
        },
        "organizer": {"me": select(lambda meeting: meeting["organizer"] == calendar.me)},
        "series_id": {
            series_id: select(lambda meeting, series_id=series_id: meeting.get("series_id") == series_id)
            for series_id in sorted({meeting["series_id"] for meeting in calendar.meetings if meeting.get("series_id")})
        },
    }


def _search_row_filters(calendar: _Calendar) -> dict[str, Any]:
    """The search arguments the live tool applies to the rows, its sort, and its page."""
    arguments: dict[str, Any] = {
        "query": {"operator": "words", "row": "name", "type": "string"},
        # A window keeps every meeting it overlaps, including one already in progress.
        "start": {"operator": "gt", "row": "endDateTime", "type": "date"},
        "end": {"operator": "lt", "row": "startDateTime", "type": "date"},
    }
    for argument, sets in _meeting_sets(calendar).items():
        arguments[argument] = {"operator": "selects", "row": "uuid", "sets": sets}
    return {
        "rows": "meetings",
        "count": "total",
        "arguments": arguments,
        "order": {
            "row": "startDateTime",
            "type": "date",
            "by": [
                {"argument": "sort", "directions": {"recent": "desc", "soonest": "asc"}},
                {"argument": "when", "directions": {"past": "desc", "upcoming": "asc", "any": "asc"}},
            ],
            "default": "asc",
        },
        "page": {
            "limit": "limit",
            "default_limit": SEARCH_DEFAULT_LIMIT,
            "returned": "returned",
            "cursor": "cursor",
            "next_cursor": "next_cursor",
        },
    }


def _search_result(calendar: _Calendar, meetings: list[dict[str, Any]], *, scope: str, include_summaries: bool):
    rows = [_search_row(calendar, meeting, include_summaries=include_summaries) for meeting in meetings]
    return _envelope(
        {
            "scope_applied": scope,
            "timezone_applied": TIMEZONE,
            "total": len(rows),
            "returned": len(rows),
            "next_cursor": None,
            "meetings": rows,
        }
    )


def _people_result(calendar: _Calendar, meetings: list[dict[str, Any]]) -> dict[str, Any]:
    people: dict[str, dict[str, Any]] = {}
    for meeting in meetings:
        for attendee in calendar.externals(meeting):
            entry = people.setdefault(
                attendee["email"],
                {"name": attendee["name"], "email": attendee["email"], "meetings": 0, "last_met": None},
            )
            entry["meetings"] += 1
            if calendar.ended(meeting):
                entry["last_met"] = max(filter(None, (entry["last_met"], meeting["start"])))
            elif "next_meeting" not in entry:
                entry["next_meeting"] = {"uuid": meeting["uuid"], "name": meeting["name"], "start": meeting["start"]}
    rows = []
    for entry in sorted(people.values(), key=lambda entry: (-entry["meetings"], entry["email"])):
        contact = calendar.contacts_by_email.get(entry["email"].lower())
        if contact and contact.get("title"):
            entry["title"] = contact["title"]
        if account := calendar.person_account(entry["email"]):
            entry["account"] = account
        rows.append(entry)
    return _envelope(
        {
            "scope_applied": "visible",
            "timezone_applied": TIMEZONE,
            "total": len(rows),
            "returned": len(rows),
            "people": rows,
        }
    )


def _search_interactions(calendar: _Calendar, read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    mine = [meeting for meeting in calendar.meetings if calendar.mine(meeting)]
    row_filters = _search_row_filters(calendar)
    interactions: list[dict[str, Any]] = []
    for include_summaries in (False, True):
        # include_summaries=true adds summary fields to past rows; its rules name it, so they win when it is set.
        view = {"view": "meetings", **({"include_summaries": True} if include_summaries else {})}
        # No anchor and no scope: the user's own calendar. An anchor widens it to every meeting the user can see.
        interactions += [
            read_interaction(
                "search_meetings",
                _search_result(calendar, mine, scope="mine", include_summaries=include_summaries),
                match_arguments={**view, "scope": None, **dict.fromkeys(_SEARCH_ANCHORS)},
                is_default=True,
                row_filters=row_filters,
            ),
            read_interaction(
                "search_meetings",
                _search_result(calendar, mine, scope="mine", include_summaries=include_summaries),
                match_arguments={**view, "scope": "mine"},
                is_default=True,
                row_filters=row_filters,
            ),
            read_interaction(
                "search_meetings",
                _search_result(calendar, calendar.meetings, scope="visible", include_summaries=include_summaries),
                match_arguments=view,
                is_default=True,
                row_filters=row_filters,
            ),
            read_interaction(
                "search_meetings",
                {},
                match_arguments={**view, "scope": "my_reports"},
                is_default=True,
                raises={
                    "error_type": "MEETING_SCOPE_UNAVAILABLE",
                    "message": "scope=my_reports needs a reporting line, and this workspace has none. Name the "
                    "teammates with user_ids instead.",
                },
            ),
        ]
    interactions.append(
        read_interaction(
            "search_meetings",
            _people_result(calendar, calendar.meetings),
            match_arguments={"view": "people"},
            is_default=True,
        )
    )
    for account_id in calendar.accounts:
        account_meetings = [meeting for meeting in calendar.meetings if meeting.get("account_id") == account_id]
        interactions.append(
            read_interaction(
                "search_meetings",
                _people_result(calendar, account_meetings),
                match_arguments={"view": "people", "account_ids": [account_id]},
            )
        )
    return interactions


def _detail(calendar: _Calendar, meeting: dict[str, Any]) -> dict[str, Any]:
    """get_meeting: the record with attendees, note, persisted summary, and the last meetings with its people."""
    attendees = []
    for attendee in meeting["attendees"]:
        internal = calendar.is_internal(attendee["email"])
        entry: dict[str, Any] = {"name": attendee["name"], "email": attendee["email"], "internal": internal}
        contact = calendar.contacts_by_email.get(attendee["email"].lower())
        if contact and contact.get("title"):
            entry["title"] = contact["title"]
        if not internal and (account := calendar.person_account(attendee["email"])):
            entry["account"] = account
        entry["rsvp"] = attendee["rsvp"]
        entry["organizer"] = calendar.user_ids_by_email.get(attendee["email"]) == meeting["organizer"]
        if calendar.ended(meeting) and meeting["recording"] == "ready":
            entry["attended"] = attendee["rsvp"] == "accepted"
        attendees.append(entry)
    recorded = meeting["recording"] == "ready"
    summary = meeting.get("summary")
    note = meeting.get("note")
    externals = {attendee["email"] for attendee in calendar.externals(meeting)}
    earlier = [
        other
        for other in calendar.meetings
        if other["start"] < meeting["start"] and externals & {attendee["email"] for attendee in other["attendees"]}
    ][-RECENT_MEETINGS:]
    if recorded:
        summary_state = "ready" if summary else "not_generated"
    else:
        summary_state = "pending" if meeting["recording"] == "scheduled" else "none"
    return {
        "uuid": meeting["uuid"],
        "name": meeting["name"],
        "startDateTime": meeting["start"],
        "endDateTime": meeting["end"],
        "mine": calendar.mine(meeting),
        "organizer": calendar.organizer_name(meeting),
        "series_id": meeting.get("series_id"),
        "meeting_link": meeting.get("meeting_link") if not calendar.ended(meeting) else None,
        "description": meeting.get("description"),
        "purpose": meeting.get("purpose"),
        "attendees": attendees,
        "accounts": [calendar.account_ref(meeting["account_id"])] if meeting.get("account_id") else [],
        "recording": {
            "state": meeting["recording"],
            "duration_min": int((_at(meeting["end"]) - _at(meeting["start"])).total_seconds() // 60)
            if recorded
            else None,
            "reason": None if recorded else ("pending" if meeting["recording"] == "scheduled" else "none"),
        },
        "note": {**note, "note_truncated": False} if note else None,
        "summary_state": summary_state,
        "summary": (
            {
                "text": summary["text"],
                "action_items": [{**item, "task_uuid": None, "done": False} for item in summary["action_items"]],
                "risks": summary["risks"],
                "summarized_at": summary["summarized_at"],
            }
            if summary
            else None
        ),
        "next_steps": None,
        "follow_up_tasks": [],
        "recent_meetings": [
            {
                "uuid": other["uuid"],
                "name": other["name"],
                "startDateTime": other["start"],
                "summary_excerpt": other["summary"]["text"][:SUMMARY_EXCERPT_CHARS] if other.get("summary") else None,
                "open_action_items": [item["title"] for item in _open_action_items(other)[:MAX_OPEN_ACTION_ITEMS]],
                "recording": other["recording"],
            }
            for other in reversed(earlier)
        ],
        "app_path": f"/meetings/{meeting['uuid']}",
    }


def _get_meeting_interactions(calendar: _Calendar, read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    details = [_detail(calendar, meeting) for meeting in calendar.meetings]
    return [
        read_interaction(
            "get_meeting",
            _envelope({"timezone_applied": TIMEZONE, "returned": len(details), "meetings": details}),
            is_default=True,
            row_filters={
                "rows": "meetings",
                "count": "returned",
                "arguments": {"meeting_uuids": {"operator": "in", "row": "uuid", "type": "string"}},
            },
        )
    ]


def _speakers(calendar: _Calendar, meeting: dict[str, Any]) -> list[dict[str, Any]]:
    speakers = []
    for attendee in meeting["attendees"]:
        speaker: dict[str, Any] = {
            "name": attendee["name"],
            "email": attendee["email"],
            "internal": calendar.is_internal(attendee["email"]),
        }
        if not speaker["internal"] and (account := calendar.person_account(attendee["email"])):
            speaker["account"] = account["name"]
        speakers.append(speaker)
    return speakers


def _transcript_matches(transcript: str, query: str) -> list[dict[str, Any]]:
    """The live in-transcript search: turns with the phrase, else turns with every word, else with any word; each
    match carries the turns either side of it as context."""
    lines = transcript.split("\n")
    offsets = [sum(len(line) + 1 for line in lines[:index]) for index in range(len(lines))]
    words = query.lower().split()
    hits = [index for index, line in enumerate(lines) if query.lower() in line.lower()]
    if not hits:
        hits = [index for index, line in enumerate(lines) if all(word in line.lower() for word in words)]
    if not hits:
        hits = [index for index, line in enumerate(lines) if any(word in line.lower() for word in words)]
    return [
        {
            "position": offsets[index],
            "speaker": lines[index].split(":", 1)[0],
            "excerpt": "\n".join(lines[max(0, index - 1) : index + 2]),
        }
        for index in hits[:MAX_TRANSCRIPT_MATCHES]
    ]


def _transcript_interactions(calendar: _Calendar, read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    interactions: list[dict[str, Any]] = []
    for meeting in calendar.meetings:
        head = {"meeting": {"uuid": meeting["uuid"], "name": meeting["name"], "startDateTime": meeting["start"]}}
        anchor = {"meeting_uuid": meeting["uuid"]}
        transcript = meeting.get("transcript")
        if transcript is None:
            reason = "pending" if meeting["recording"] == "scheduled" else "none"
            interactions.append(
                read_interaction(
                    "read_meeting_transcript",
                    _envelope({**head, "status": reason, "reason": reason, "speakers": [], "total_chars": 0}),
                    match_arguments=anchor,
                )
            )
            continue
        ready = {**head, "status": "ready", "reason": None, "speakers": _speakers(calendar, meeting)}
        interactions.append(
            read_interaction(
                "read_meeting_transcript",
                _envelope(
                    {
                        **ready,
                        "total_chars": len(transcript),
                        "offset": 0,
                        "next_offset": None,
                        "text": transcript[:TRANSCRIPT_WINDOW_CHARS],
                    }
                ),
                match_arguments={**anchor, "query": None},
            )
        )
        interactions += [
            read_interaction(
                "read_meeting_transcript",
                _envelope({**ready, "total_chars": len(transcript), "matches": _transcript_matches(transcript, term)}),
                match_arguments=anchor,
                match_query_contains=term,
            )
            for term in meeting["transcript_query_terms"]
        ]
        # A query the transcript never mentions finds no passage.
        interactions.append(
            read_interaction(
                "read_meeting_transcript",
                _envelope({**ready, "total_chars": len(transcript), "matches": []}),
                match_arguments=anchor,
            )
        )
    interactions.append(
        read_interaction(
            "read_meeting_transcript",
            {},
            is_default=True,
            raises={
                "error_type": "MEETING_NOT_FOUND",
                "message": "No meeting {meeting_uuid} is visible to you. Use a uuid returned by search_meetings.",
            },
        )
    )
    return interactions


def _busy(calendar: _Calendar, addresses: list[str]) -> list[tuple[datetime, datetime]]:
    """Meetings the people attend and have not declined."""
    return [
        (_at(meeting["start"]), _at(meeting["end"]))
        for meeting in calendar.meetings
        if any(attendee["email"] in addresses and attendee["rsvp"] != "declined" for attendee in meeting["attendees"])
    ]


def _free_slots(calendar: _Calendar, addresses: list[str]) -> list[dict[str, str]]:
    """Working-hours time between busy meetings in the fixture's declared business timezone."""
    hours = calendar.working_hours
    zone = ZoneInfo(TIMEZONE)
    busy = sorted((start.astimezone(zone), end.astimezone(zone)) for start, end in _busy(calendar, addresses))
    slots = []
    day = date.fromisoformat(calendar.horizon["start"])
    while day <= date.fromisoformat(calendar.horizon["end"]):
        if _WEEKDAYS[day.weekday()] in hours["days"]:
            cursor = datetime.combine(day, time.fromisoformat(hours["start"]), zone)
            close = datetime.combine(day, time.fromisoformat(hours["end"]), zone)
            for start, end in busy:
                if end <= cursor or start >= close:
                    continue
                if start > cursor:
                    slots.append({"start": cursor.isoformat(), "end": start.isoformat()})
                cursor = max(cursor, end)
            if cursor < close:
                slots.append({"start": cursor.isoformat(), "end": close.isoformat()})
        day += timedelta(days=1)
    return slots


def _availability_interactions(calendar: _Calendar, read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    row_filters = {
        "rows": "slots",
        "count": "total",
        "arguments": {
            "start": {"operator": "gt", "row": "end", "type": "date"},
            "end": {"operator": "lt", "row": "start", "type": "date"},
        },
        "clip": {
            "start": "start",
            "end": "end",
            "start_row": "start",
            "end_row": "end",
            "minutes": "duration_min",
            "default_minutes": AVAILABILITY_DEFAULT_MINUTES,
        },
        "order": {"row": "start", "type": "date", "by": [], "default": "asc"},
        "page": {"limit": "max_slots", "default_limit": AVAILABILITY_DEFAULT_SLOTS, "returned": "returned"},
    }

    def result(checked: list[str], unknown: list[dict[str, str]]) -> dict[str, Any]:
        slots = _free_slots(calendar, checked)
        return {
            "timezone_applied": TIMEZONE,
            "working_hours": calendar.working_hours,
            "checked": checked,
            "total": len(slots),
            "returned": len(slots),
            "slots": slots,
            "unknown_availability": unknown,
        }

    interactions = [
        read_interaction(
            "search_availability",
            result([calendar.me_email], []),
            match_arguments={"attendee_emails": attendees},
            row_filters=row_filters,
        )
        for attendees in (None, [])
    ]
    for user_id, user in calendar.users.items():
        if user_id == calendar.me:
            continue
        interactions.append(
            read_interaction(
                "search_availability",
                result([calendar.me_email, user["email"]], []),
                match_arguments={"attendee_emails": [user["email"]]},
                row_filters=row_filters,
            )
        )
    externals = sorted(
        {*calendar.contacts_by_email, *(a["email"] for m in calendar.meetings for a in calendar.externals(m))}
    )
    interactions += [
        read_interaction(
            "search_availability",
            result([calendar.me_email], [{"email": address, "reason": "external"}]),
            match_arguments={"attendee_emails": [address]},
            row_filters=row_filters,
        )
        for address in externals
    ]
    return interactions


def _not_found(read_interaction: ReadInteraction, tool: str) -> dict[str, Any]:
    return read_interaction(
        tool,
        {},
        access="write",
        data_updates={"meetings": {}},
        is_default=True,
        raises={
            "error_type": "MEETING_NOT_FOUND",
            "message": "No meeting {meeting_uuid} is visible to you. Use a uuid returned by search_meetings.",
        },
    )


def _refusal(read_interaction: ReadInteraction, tool: str, match: dict[str, Any], error_type: str, message: str):
    return read_interaction(
        tool,
        {},
        access="write",
        data_updates={"meetings": {}},
        match_arguments=match,
        raises={"error_type": error_type, "message": message},
    )


def _write_interactions(calendar: _Calendar, read_interaction: ReadInteraction) -> list[dict[str, Any]]:
    new_uuid = meeting_uuid(calendar.new_meeting_key)
    interactions = [
        read_interaction(
            "create_meeting",
            {
                "meeting": {
                    "uuid": new_uuid,
                    "name": None,
                    "startDateTime": None,
                    "endDateTime": None,
                    "meeting_link": f"https://meet.example.com/{calendar.new_meeting_key}",
                    "series_id": None,
                },
                "invited": [],
                "notified": None,
                "purpose_set": None,
            },
            access="write",
            data_updates={"meetings": {calendar.new_meeting_key: {"created": True}}},
            is_default=True,
        )
    ]
    for meeting in calendar.meetings:
        anchor = {"meeting_uuid": meeting["uuid"]}
        record = {
            "uuid": meeting["uuid"],
            "name": meeting["name"],
            "startDateTime": meeting["start"],
            "endDateTime": meeting["end"],
            "series_id": meeting.get("series_id"),
        }
        organizer = calendar.users[meeting["organizer"]]["name"]
        if meeting["organizer"] != calendar.me:
            interactions += [
                _refusal(
                    read_interaction,
                    tool,
                    anchor,
                    "MEETING_NOT_YOURS",
                    f"Only the organizer, {organizer}, can change or cancel {meeting['name']}.",
                )
                for tool in ("update_meeting", "cancel_meeting")
            ]
        else:
            scopes = (
                {"occurrence": 1, "series": calendar.remaining_occurrences(meeting)}
                if meeting.get("series_id")
                else {None: 1}
            )
            if meeting.get("series_id"):
                interactions += [
                    _refusal(
                        read_interaction,
                        tool,
                        {**anchor, "series_scope": None},
                        "MEETING_SERIES_SCOPE_REQUIRED",
                        f"{meeting['name']} is a recurring meeting. Pass series_scope='occurrence' for this one or "
                        "'series' for every remaining occurrence.",
                    )
                    for tool in ("update_meeting", "cancel_meeting")
                ]
            for scope, occurrences in scopes.items():
                match = {**anchor, "series_scope": scope} if scope is not None else anchor
                interactions += [
                    read_interaction(
                        "update_meeting",
                        {"meeting": dict(record), "changed": [], "notified": None, "occurrences_affected": occurrences},
                        access="write",
                        data_updates={"meetings": {meeting["key"]: {"updated": scope or "occurrence"}}},
                        match_arguments=match,
                    ),
                    read_interaction(
                        "cancel_meeting",
                        {"cancelled": True, "occurrences_cancelled": occurrences, "notified": None},
                        access="write",
                        data_updates={"meetings": {meeting["key"]: {"cancelled": scope or "occurrence"}}},
                        match_arguments=match,
                    ),
                ]
        interactions += _recording_interactions(calendar, read_interaction, meeting, anchor)
    interactions += [
        _not_found(read_interaction, tool) for tool in ("update_meeting", "cancel_meeting", "set_meeting_recording")
    ]
    for purpose in calendar.purposes:
        for label in dict.fromkeys((purpose, purpose.lower())):
            interactions.append(
                read_interaction(
                    "set_meeting_purpose",
                    {"updated": [{"purpose": purpose}], "failed": []},
                    access="write",
                    data_updates={"meeting_purposes": {purpose: "set"}},
                    match_arguments={"purpose": label},
                    is_default=True,
                )
            )
    interactions.append(
        read_interaction(
            "set_meeting_purpose",
            {},
            access="write",
            data_updates={"meeting_purposes": {}},
            is_default=True,
            raises={
                "error_type": "MEETING_PURPOSE_UNKNOWN",
                "message": "No meeting purpose is named '{purpose}'. Options: " + ", ".join(calendar.purposes) + ".",
            },
        )
    )
    return interactions


def _recording_interactions(
    calendar: _Calendar, read_interaction: ReadInteraction, meeting: dict[str, Any], anchor: dict[str, Any]
) -> list[dict[str, Any]]:
    if not calendar.mine(meeting):
        return [
            _refusal(
                read_interaction,
                "set_meeting_recording",
                anchor,
                "MEETING_NOT_YOURS",
                f"You are not an attendee of {meeting['name']}, so you cannot change its recording.",
            )
        ]
    if not calendar.upcoming(meeting):
        return [
            _refusal(
                read_interaction,
                "set_meeting_recording",
                anchor,
                "MEETING_ALREADY_ENDED",
                f"{meeting['name']} ended at {meeting['end']}. The notetaker can no longer join or leave it, and "
                "its completed recording and transcript are kept.",
            )
        ]
    head = {"uuid": meeting["uuid"], "name": meeting["name"], "startDateTime": meeting["start"]}
    future = sum(1 for other in calendar.series(meeting) if other["start"] >= meeting["start"] and calendar.mine(other))
    interactions = [
        _refusal(
            read_interaction,
            "set_meeting_recording",
            {**anchor, "recording": "join_now"},
            "MEETING_INVALID_ARGUMENTS",
            f"{meeting['name']} has not started; join_now sends the notetaker into a meeting in progress. Use "
            "recording='on' to schedule it.",
        )
    ]
    for recording, state in (("on", "scheduled"), ("off", "off")):
        for series_scope, occurrences in (("occurrence", 1), ("future_occurrences", future)):
            interactions.append(
                read_interaction(
                    "set_meeting_recording",
                    {"meeting": head, "recording": state, "occurrences_affected": occurrences, "errors": []},
                    access="write",
                    data_updates={"meetings": {meeting["key"]: {"recording": state, "series_scope": series_scope}}},
                    match_arguments={**anchor, "recording": recording, "series_scope": series_scope},
                )
            )
    return interactions


def build_meeting_catalog_interactions(
    meeting_objects: dict[str, Any],
    email_objects: dict[str, Any],
    record_objects: dict[str, Any],
    read_interaction: ReadInteraction,
) -> list[dict[str, Any]]:
    calendar = _Calendar(meeting_objects, email_objects, record_objects)
    return [
        *_search_interactions(calendar, read_interaction),
        *_get_meeting_interactions(calendar, read_interaction),
        *_transcript_interactions(calendar, read_interaction),
        *_availability_interactions(calendar, read_interaction),
        *_write_interactions(calendar, read_interaction),
    ]


__all__ = ["build_meeting_catalog_interactions", "meeting_uuid"]
