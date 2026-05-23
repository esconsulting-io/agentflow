"""
Meetings entity resolver - resolves @ mention refs for calendar meetings.

Selected meeting chips in chat are sent as context_refs. This resolver fetches
meeting details and emits compact context for the model.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import re
from typing import Any

from framework.context.entity_resolvers import entity_resolver
from framework.context.resolvers._formatting import xml_attr
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

MEETINGS_CONTEXT_RESOLVER_MAX_CONCURRENCY = 8
MEETING_NOTE_EXCERPT_CHARS = 2500
MEETING_TRANSCRIPT_SUMMARY_EXCERPT_CHARS = 2500


MEETING_CONTEXT_QUERY = """
query ResolveMentionMeeting($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    name
    description
    startDateTime
    endDateTime
    timezone
    meetingLink
    isRecurring
    hasBotScheduled
    transcriptSummary
    transcriptActionItems
    transcriptRisks
    attendees {
      name
      email
      isInternal
      responseStatus
    }
    note {
      uuid
      name
      body
      updatedAt
    }
  }
}
"""


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _strip_markdownish(raw: str, *, max_chars: int) -> str:
    text = re.sub(r"\n{3,}", "\n\n", raw.strip())
    text = re.sub(r"[ \t]+", " ", text)
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "..."
    return text


def _format_transcript_items(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    labels: list[str] = []
    for item in value[:6]:
        if isinstance(item, str):
            label = _clean(item)
        elif isinstance(item, dict):
            label = next(
                (
                    _clean(item.get(key))
                    for key in ("text", "description", "title", "name", "content", "item", "actionItem", "risk")
                    if _clean(item.get(key))
                ),
                "",
            )
        else:
            label = _clean(item)
        if label:
            labels.append(_strip_markdownish(label, max_chars=300))
    return labels


def _format_time_range(meeting: dict[str, Any]) -> str | None:
    start_raw = _clean(meeting.get("startDateTime"))
    end_raw = _clean(meeting.get("endDateTime"))
    if not start_raw:
        return None
    try:
        start = datetime.fromisoformat(start_raw)
        if end_raw:
            end = datetime.fromisoformat(end_raw)
            return f"{start:%Y-%m-%d %I:%M %p} - {end:%I:%M %p}"
        return f"{start:%Y-%m-%d %I:%M %p}"
    except ValueError:
        return f"{start_raw} - {end_raw}" if end_raw else start_raw


def _attendee_label(attendee: dict[str, Any]) -> str | None:
    name = _clean(attendee.get("name"))
    email = _clean(attendee.get("email"))
    label = f"{name} <{email}>" if name and email and name.lower() != email.lower() else name or email
    if not label:
        return None
    if attendee.get("isInternal") is True:
        label += " (internal)"
    elif attendee.get("isInternal") is False:
        label += " (external)"
    status = _clean(attendee.get("responseStatus"))
    if status:
        label += f", {status}"
    return label


def _append_attendee_context(lines: list[str], meeting: dict[str, Any]) -> None:
    attendees = meeting.get("attendees")
    if not isinstance(attendees, list) or not attendees:
        return
    labels = [_attendee_label(attendee) for attendee in attendees if isinstance(attendee, dict)]
    labels = [label for label in labels if label]
    if labels:
        lines.append(f"- Attendees ({len(attendees)}): {', '.join(labels[:12])}")


def _append_transcript_context(lines: list[str], meeting: dict[str, Any]) -> None:
    transcript_summary = _clean(meeting.get("transcriptSummary"))
    if transcript_summary:
        lines.append(
            "- Transcript summary: "
            + _strip_markdownish(transcript_summary, max_chars=MEETING_TRANSCRIPT_SUMMARY_EXCERPT_CHARS)
        )

    action_items = _format_transcript_items(meeting.get("transcriptActionItems"))
    if action_items:
        lines.append(f"- Transcript action items: {', '.join(action_items)}")

    risks = _format_transcript_items(meeting.get("transcriptRisks"))
    if risks:
        lines.append(f"- Transcript risks: {', '.join(risks)}")


def _format_meeting_context(meeting: dict[str, Any], *, fallback_id: str, fallback_name: str) -> tuple[str, str, str]:
    meeting_id = _clean(meeting.get("uuid")) or fallback_id
    name = _clean(meeting.get("name")) or fallback_name or "Meeting"
    lines = [f'<meeting_context id="{xml_attr(meeting_id)}" name="{xml_attr(name)}">']

    time_range = _format_time_range(meeting)
    if time_range:
        timezone = _clean(meeting.get("timezone"))
        lines.append(f"- Time: {time_range}" + (f" {timezone}" if timezone else ""))
    if meeting.get("isRecurring") is not None:
        lines.append(f"- Recurring: {bool(meeting.get('isRecurring'))}")
    if meeting.get("hasBotScheduled") is not None:
        lines.append(f"- Recording bot scheduled: {bool(meeting.get('hasBotScheduled'))}")
    if meeting.get("meetingLink"):
        lines.append(f"- Meeting link: {meeting['meetingLink']}")
    if meeting.get("description"):
        lines.append(f"- Description: {_strip_markdownish(str(meeting['description']), max_chars=1200)}")

    _append_attendee_context(lines, meeting)
    _append_transcript_context(lines, meeting)

    note = meeting.get("note")
    if isinstance(note, dict):
        note_body = _clean(note.get("body"))
        if note_body:
            lines.append(f"- Meeting note: {_strip_markdownish(note_body, max_chars=MEETING_NOTE_EXCERPT_CHARS)}")
        if note.get("updatedAt"):
            lines.append(f"- Note updated: {note['updatedAt']}")

    lines.append("</meeting_context>")
    return meeting_id, name, "\n".join(lines)


async def _resolve_single(ref: dict[str, Any]) -> dict[str, Any] | None:
    ref_type = _clean(ref.get("ref_type")).replace("-", "_").lower()
    meeting_id = _clean(ref.get("ref_id"))
    if ref_type not in {"meeting", "calendar_event"}:
        logger.warning(f"Unknown meetings entity type for context resolution: {ref_type}")
        return None
    if not meeting_id:
        return None

    try:
        data = await execute_graphql(
            "ResolveMentionMeeting",
            MEETING_CONTEXT_QUERY,
            variables={"uuid": meeting_id},
            tool_name="meetings_entity_resolver",
        )
        meeting = data.get("meeting") if isinstance(data, dict) else None
        if not isinstance(meeting, dict):
            return None
        resolved_id, name, content = _format_meeting_context(
            meeting,
            fallback_id=meeting_id,
            fallback_name=_clean(ref.get("label")),
        )
        return {
            "system": "meetings",
            "type": "meeting",
            "id": resolved_id,
            "name": name,
            "content": content,
        }
    except (RuntimeError, ValueError, TypeError, KeyError, ToolError) as exc:
        logger.warning(f"Failed to resolve meeting mention {meeting_id}: {exc}")
        return None


@entity_resolver("meetings")
async def resolve_meeting_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve meeting @ mentions via GraphQL."""
    sem = asyncio.Semaphore(MEETINGS_CONTEXT_RESOLVER_MAX_CONCURRENCY)

    async def _resolve_bounded(ref: dict[str, Any]) -> dict[str, Any] | None:
        async with sem:
            return await _resolve_single(ref)

    results = await asyncio.gather(*(_resolve_bounded(ref) for ref in refs), return_exceptions=True)
    return [result for result in results if isinstance(result, dict)]
