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
from framework.tools.result_summarizers import _summarize_records, _summarize_slack_messages, _summarize_tasks

# ---------------------------------------------------------------------------
# Draft summarizers (same (dict, str) -> dict interface)
# ---------------------------------------------------------------------------


def _summarize_draft_email(content: dict[str, Any], _type: str) -> dict[str, Any]:
    body = content.get("body") or ""
    return {
        "to": content.get("to", "?"),
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": content.get("subject", "?"),
        "body_preview": body[:200] if isinstance(body, str) else "",
    }


def _summarize_draft_meeting_invite(content: dict[str, Any], _type: str) -> dict[str, Any]:
    desc = content.get("description")
    return {
        "name": content.get("name", "?"),
        "start": content.get("startDateTime", "?"),
        "end": content.get("endDateTime"),
        "attendees": content.get("attendees"),
        "description_preview": desc[:200] if isinstance(desc, str) else None,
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
    desc = content.get("description")
    return {
        "name": content.get("name", "?"),
        "due_at": content.get("dueAt") or None,
        "assignee_count": len(assignees) if isinstance(assignees, list) else 0,
        "description_preview": desc[:200] if isinstance(desc, str) else None,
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


def _summarize_report(content: dict[str, Any], _type: str) -> dict[str, Any]:
    body = content.get("content") or ""
    return {
        "title": content.get("title", "?"),
        "content_preview": body[:200] if isinstance(body, str) else "",
    }


# ---------------------------------------------------------------------------
# Prompt blocks — LLM instructions for emitting artifact XML tags.
# Stored alongside the artifact registration so everything is in one place.
# ---------------------------------------------------------------------------

DRAFT_EMAIL_PROMPT = """\
**Email Draft:**
`<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`
Required: to, subject, body. Optional: cc, bcc, attachments, thread_id, \
in_reply_to, references.
For replies in an existing thread, include threading fields so the draft \
lands in the correct thread:
- `<thread_id>provider thread ID</thread_id>` (e.g. Gmail threadId from \
email_threads or get_email)
- `<in_reply_to>Message-ID of the email being replied to</in_reply_to>` \
(messageId from get_email)
- `<references>space-separated Message-IDs</references>` (from email headers)
When attachments are relevant, include attachment filenames from user-uploaded \
conversation files.
Preferred attachments format: \
`<attachments>[{"file_id":"...","name":"..."}]</attachments>`; fallback: \
comma-separated names.
To revise: add `id="art_xxx"` attribute."""

DRAFT_MEETING_INVITE_PROMPT = """\
**Meeting Scheduler:**
`<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime>\
<endDateTime>ISO</endDateTime><attendees>email1,email2</attendees>\
<description>...</description></draft_meeting_invite>`
Required: name, startDateTime, endDateTime. Optional: attendees, description.
To revise: add `id="art_xxx"` attribute.
Use this when proposing a *new* meeting the user can edit + save + schedule. \
Use `<meetings>` to list existing meetings by `uuid` (so the UI can open the \
live sidebar for latest details)."""

DRAFT_SLACK_MESSAGE_PROMPT = """\
**Slack Draft:**
`<draft_slack_message><channel>...</channel><text>...</text>\
<thread_ts>...</thread_ts>\
<scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at>\
</draft_slack_message>`
Required: channel, text. Optional: thread_ts, scheduled_at.
Use `scheduled_at` only for scheduled Slack delivery and provide it as an \
absolute ISO 8601 datetime with `Z` or an explicit timezone offset.
Use this when drafting a Slack message for user review/edit before sending \
or scheduling.
To revise: add `id="art_xxx"` attribute."""

DRAFT_TASK_PROMPT = """\
**Task Draft:**
`<draft_task>{"name":"...","description":"...","dueAt":"ISO",\
"assignees":[{"userId":"...","email":"..."}],\
"record":{"id":"...","name":"...","type":"account"}}</draft_task>`
Required: name. Optional: description, dueAt, assignees, record.
If `record` is included, `record.id` is required.
The user can review, edit, and save the task.
Use this only for a normal task the user or team should track.
Do not use `<draft_task>` when the request is for the agent to wake this \
conversation later, follow up at a specific time, or run on a recurring \
cadence; use `<draft_scheduled_task>` instead.
To revise: add `id="art_xxx"` attribute."""

DRAFT_SCHEDULED_TASK_PROMPT = """\
**Scheduled Task Draft:**
`<draft_scheduled_task>{"name":"...","instructions":"...",\
"scheduleKind":"ONCE","runAt":"ISO",\
"schedule":"0 9 * * 1-5","timezone":"America/New_York"}\
</draft_scheduled_task>`
Required: name, instructions, scheduleKind.
If `scheduleKind` is `ONCE`, include `runAt`.
If `scheduleKind` is `RECURRING`, include `schedule` and `timezone`.
Use this when the user should review, edit, and save an agent scheduled \
task that wakes this conversation later.
Use `<draft_scheduled_task>` instead of `<draft_task>` whenever the request \
is for a future conversation follow-up, a specific future run time, or a \
recurring cadence.
To revise: add `id="art_xxx"` attribute."""

REPORT_PROMPT = """\
**Report:**
`<report><title>...</title><content>...markdown...</content></report>`
Required: title, content.
The `content` field is full Markdown — use headings, lists, tables, \
bold/italic, code blocks, and images via `![alt](url)`.
Do NOT repeat the title as the first heading inside `content` — the \
title is already displayed separately above the document body.
For charts, embed a fenced code block with language `chart` containing \
a JSON object: `{"type":"bar","series":[...],"categories":[...]}`.
Use this when the user asks for a report, summary document, analysis, \
or any structured document meant for reading or export.
Do not use this for short inline answers — use it only when the user \
wants a standalone document they can review, edit, and download.
To revise: add `id="art_xxx"` attribute."""

SLACK_CHANNEL_HISTORY_PROMPT = """\
**Slack Channel History:**
`<slack_channel_history ref="CACHE_ID" />` — use this after fetching channel \
history. When the tool result includes a `cache_id`, emit the self-closing ref \
tag. The system resolves the full payload automatically.
For small uncached results, wrap the full JSON payload: \
`<slack_channel_history>{...}</slack_channel_history>`
To revise: add `id="art_xxx"` attribute."""

SLACK_THREAD_HISTORY_PROMPT = """\
**Slack Thread History:**
`<slack_thread_history ref="CACHE_ID" />` — use this after fetching thread \
replies. When the tool result includes a `cache_id`, emit the self-closing ref \
tag. The system resolves the full payload automatically.
For small uncached results, wrap the full JSON payload: \
`<slack_thread_history>{...}</slack_thread_history>`
To revise: add `id="art_xxx"` attribute."""

# ---------------------------------------------------------------------------
# Action artifacts (user-editable drafts with state transitions)
# ---------------------------------------------------------------------------

artifact(
    type="draft_email",
    label="Email",
    icon="email",
    summarizer=_summarize_draft_email,
    default_status="Draft",
    streaming_status="Composing",
    actions={"sent": "sent_at"},
    prompt=DRAFT_EMAIL_PROMPT,
    agent="MainAgent",
)

artifact(
    type="draft_meeting_invite",
    label="Meeting Invitation",
    icon="calendar",
    summarizer=_summarize_draft_meeting_invite,
    default_status="Draft",
    streaming_status="Composing",
    actions={"scheduled": "scheduled_at"},
    prompt=DRAFT_MEETING_INVITE_PROMPT,
    agent="MainAgent",
)

artifact(
    type="draft_slack_message",
    label="Slack Message",
    icon="chat",
    summarizer=_summarize_draft_slack_message,
    default_status="Draft",
    streaming_status="Composing",
    actions={"sent": "sent_at", "scheduled": "scheduled_at"},
    prompt=DRAFT_SLACK_MESSAGE_PROMPT,
    agent="MainAgent",
)

artifact(
    type="draft_task",
    label="Task",
    icon="checklist",
    summarizer=_summarize_draft_task,
    default_status="Draft",
    streaming_status="Composing",
    actions={"created": "created_at"},
    prompt=DRAFT_TASK_PROMPT,
    agent="MainAgent",
)

artifact(
    type="draft_scheduled_task",
    label="Scheduled Task",
    icon="schedule",
    summarizer=_summarize_draft_scheduled_task,
    default_status="Draft",
    streaming_status="Composing",
    actions={"scheduled": None, "deleted": None},
    prompt=DRAFT_SCHEDULED_TASK_PROMPT,
    agent="MainAgent",
)

artifact(
    type="draft_plan",
    label="Plan",
    icon="checklist",
    summarizer=_summarize_draft_plan,
    default_status="Draft",
    streaming_status="Planning",
)

# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

artifact(
    type="report",
    label="Report",
    icon="description",
    summarizer=_summarize_report,
    default_status="Ready",
    streaming_status="Writing",
    actions={"viewed": "viewed_at", "downloaded": "downloaded_at"},
    prompt=REPORT_PROMPT,
    agent="MainAgent",
)

# ---------------------------------------------------------------------------
# Communication history
# ---------------------------------------------------------------------------

artifact(
    type="slack_channel_history",
    label="Slack Channel History",
    icon="chat",
    summarizer=_summarize_slack_messages,
    default_status="Loaded",
    streaming_status="Loading",
    prompt=SLACK_CHANNEL_HISTORY_PROMPT,
    agent="MainAgent",
)

artifact(
    type="slack_thread_history",
    label="Slack Thread History",
    icon="chat",
    summarizer=_summarize_slack_messages,
    default_status="Loaded",
    streaming_status="Loading",
    prompt=SLACK_THREAD_HISTORY_PROMPT,
    agent="MainAgent",
)

# ---------------------------------------------------------------------------
# Data display (registered here because the tool names don't map cleanly
# to artifact type names via the cache_ref auto-registration mechanism)
# ---------------------------------------------------------------------------

artifact(
    type="records_table",
    label="Records",
    icon="table",
    summarizer=_summarize_records,
    default_status="Loaded",
    streaming_status="Loading",
    supports_streaming=False,
)

artifact(
    type="tasks",
    label="Tasks",
    icon="checklist",
    summarizer=_summarize_tasks,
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
