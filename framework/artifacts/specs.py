"""
Artifact type registrations.

Draft and Slack artifact types are registered here. Cache-ref artifact
types (health, summary, recommendations, news, timelines, records_table)
auto-register via ``@tool(cache_ref=True, summarizer=...)`` — no entry
needed in this file.

Summarizers follow the ``(dict, str) -> dict`` interface.
"""

from __future__ import annotations

from typing import Any

from framework.artifacts.artifact import artifact
from framework.tools.result_summarizers import _summarize_records, _summarize_slack_messages

# ---------------------------------------------------------------------------
# Draft summarizers (same (dict, str) -> dict interface)
# ---------------------------------------------------------------------------


def _summarize_draft_email(content: dict[str, Any], _type: str) -> dict[str, Any]:
    return {
        "to": content.get("to", "?"),
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": content.get("subject", "?"),
        "body_preview": (content.get("body") or "")[:200],
    }


def _summarize_draft_meeting_invite(content: dict[str, Any], _type: str) -> dict[str, Any]:
    return {
        "name": content.get("name", "?"),
        "start": content.get("startDateTime", "?"),
        "end": content.get("endDateTime"),
        "attendees": content.get("attendees"),
        "description_preview": (content.get("description") or "")[:200] or None,
    }


def _summarize_draft_slack_message(content: dict[str, Any], _type: str) -> dict[str, Any]:
    text = content.get("text") or ""
    return {
        "channel": content.get("channel", "?"),
        "thread_ts": content.get("thread_ts") or None,
        "scheduled_at": content.get("scheduled_at") or None,
        "text_preview": text[:200] if isinstance(text, str) else "",
    }


def _summarize_draft_task(content: dict[str, Any], _type: str) -> dict[str, Any]:
    assignees = content.get("assignees") or []
    return {
        "name": content.get("name", "?"),
        "due_at": content.get("dueAt") or None,
        "assignee_count": len(assignees) if isinstance(assignees, list) else 0,
        "description_preview": (content.get("description") or "")[:200] or None,
    }


def _summarize_draft_scheduled_task(content: dict[str, Any], _type: str) -> dict[str, Any]:
    return {
        "name": content.get("name", "?"),
        "schedule_kind": content.get("scheduleKind", "?"),
        "run_at": content.get("runAt"),
        "schedule": content.get("schedule"),
        "timezone": content.get("timezone"),
    }


def _summarize_draft_plan(content: dict[str, Any], _type: str) -> dict[str, Any]:
    steps = content.get("steps", [])
    return {
        "title": content.get("title") or content.get("original_query", "?"),
        "step_count": len(steps),
        "step_names": [s.get("content", "?") for s in steps if isinstance(s, dict)][:5],
    }


# ---------------------------------------------------------------------------
# Action artifacts (user-editable drafts with state transitions)
# ---------------------------------------------------------------------------

artifact(
    type="draft_email",
    label="Email",
    inline_title="Email draft",
    icon="email",
    summarizer=_summarize_draft_email,
    default_status="Draft",
    streaming_status="Composing",
    actions={"sent": "sent_at"},
)

artifact(
    type="draft_meeting_invite",
    label="Meeting Invitation",
    inline_title="Meeting draft",
    icon="calendar",
    summarizer=_summarize_draft_meeting_invite,
    default_status="Draft",
    streaming_status="Composing",
    actions={"scheduled": "scheduled_at"},
)

artifact(
    type="draft_slack_message",
    label="Slack Message",
    inline_title="Slack draft",
    icon="chat",
    summarizer=_summarize_draft_slack_message,
    default_status="Draft",
    streaming_status="Composing",
    actions={"sent": "sent_at", "scheduled": "scheduled_at"},
)

artifact(
    type="draft_task",
    label="Task",
    inline_title="Task draft",
    icon="checklist",
    summarizer=_summarize_draft_task,
    default_status="Draft",
    streaming_status="Composing",
    actions={"created": "created_at"},
)

artifact(
    type="draft_scheduled_task",
    label="Scheduled Task",
    inline_title="Scheduled task draft",
    icon="schedule",
    summarizer=_summarize_draft_scheduled_task,
    default_status="Draft",
    streaming_status="Composing",
    actions={"scheduled": None, "deleted": None},
)

artifact(
    type="draft_plan",
    label="Plan",
    inline_title="Plan",
    icon="checklist",
    summarizer=_summarize_draft_plan,
    default_status="Draft",
    streaming_status="Planning",
)

# ---------------------------------------------------------------------------
# Communication history
# ---------------------------------------------------------------------------

artifact(
    type="slack_channel_history",
    label="Slack Channel History",
    inline_title="Slack channel history",
    icon="chat",
    summarizer=_summarize_slack_messages,
    default_status="Loaded",
    streaming_status="Loading",
)

artifact(
    type="slack_thread_history",
    label="Slack Thread History",
    inline_title="Slack thread history",
    icon="chat",
    summarizer=_summarize_slack_messages,
    default_status="Loaded",
    streaming_status="Loading",
)

# ---------------------------------------------------------------------------
# Data display (records_table uses general-purpose list_records/search_records
# tools, not a dedicated @tool(cache_ref=True), so it stays here)
# ---------------------------------------------------------------------------

artifact(
    type="records_table",
    label="Records",
    inline_title="Records table",
    icon="table",
    summarizer=_summarize_records,
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
)

# ---------------------------------------------------------------------------
# Inline display (rendered directly in the chat, not in the right panel)
# ---------------------------------------------------------------------------


def _summarize_calendar(content: dict[str, Any], _type: str) -> dict[str, Any]:
    meetings = content.get("meetings") or content.get("items") or []
    return {
        "meeting_count": len(meetings) if isinstance(meetings, list) else 0,
        "view": content.get("view"),
        "start_date": content.get("start_date"),
        "end_date": content.get("end_date"),
    }


artifact(
    type="calendar",
    label="Calendar",
    inline_title="Calendar",
    icon="calendar_month",
    summarizer=_summarize_calendar,
    display_mode="inline",
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
)

# Other cache-ref types (account_health, account_summary, company_news,
# account_recommendations, account_activity_timeline, contact_activity_timeline)
# auto-register via @tool(cache_ref=True) — no entries needed here.
