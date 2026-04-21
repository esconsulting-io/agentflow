"""
Framework-shipped artifact defaults — read at bootstrap time and upserted
into each tenant's ``artifacts`` table.

Each entry carries metadata + the ``summarizer_name`` key into the
``framework.artifacts.summarizers`` registry. Bootstrap also reads
``default_agents`` to populate the ``agent_artifacts`` junction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
import uuid

# Stable namespace so the same artifact name always maps to the same UUID
# across processes and tenants.
_ARTIFACT_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000002")


def artifact_id_for(name: str) -> str:
    """Deterministic UUID for a framework-shipped artifact, keyed on name."""
    return str(uuid.uuid5(_ARTIFACT_ID_NAMESPACE, name))


@dataclass(slots=True)
class ArtifactDefault:
    name: str
    description: str
    body: str  # the teaching prompt
    label: str
    icon: str
    default_status: str = "Draft"
    streaming_status: str = ""
    actions: dict[str, str | None] = field(default_factory=dict)
    supports_streaming: bool = True
    display_mode: str = "panel"
    summarizer_name: str | None = None
    default_agents: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return artifact_id_for(self.name)


_MAIN_AGENT = "MainAgent"


_DEFAULTS_LIST: list[ArtifactDefault] = [
    ArtifactDefault(
        name="draft_email",
        description="An email draft the user can review, edit, and send.",
        body=(
            "**Email Draft:**\n"
            "`<draft_email><to>...</to><subject>...</subject><body>...</body></draft_email>`\n"
            "Required: to, subject, body. Optional: cc, bcc, attachments, thread_id, in_reply_to, references.\n"
            "For replies in an existing thread, include threading fields so the draft lands in the correct thread:\n"
            "- `<thread_id>provider thread ID</thread_id>` (e.g. Gmail threadId from email_threads or get_email)\n"
            "- `<in_reply_to>Message-ID of the email being replied to</in_reply_to>` (messageId from get_email)\n"
            "- `<references>space-separated Message-IDs</references>` (from email headers)\n"
            "When attachments are relevant, include attachment filenames from user-uploaded conversation files.\n"
            'Preferred attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`; '
            "fallback: comma-separated names.\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Email",
        icon="email",
        actions={"sent": "sent_at"},
        streaming_status="Composing",
        summarizer_name="draft_email",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="draft_meeting_invite",
        description="A meeting invitation the user can review, edit, and schedule.",
        body=(
            "**Meeting Scheduler:**\n"
            "`<draft_meeting_invite><name>...</name><startDateTime>ISO</startDateTime>"
            "<endDateTime>ISO</endDateTime><attendees>email1,email2</attendees>"
            "<description>...</description></draft_meeting_invite>`\n"
            "Required: name, startDateTime, endDateTime. Optional: attendees, description.\n"
            'To revise: add `id="art_xxx"` attribute.\n'
            "Use this when proposing a *new* meeting the user can edit + save + schedule. "
            "Use `<meetings>` to list existing meetings by `uuid` (so the UI can open the live "
            "sidebar for latest details)."
        ),
        label="Meeting Invitation",
        icon="calendar",
        actions={"scheduled": "scheduled_at"},
        streaming_status="Composing",
        summarizer_name="draft_meeting_invite",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="draft_plan",
        description="A multi-step plan the agent has produced for review.",
        body="",  # no LLM-emitted teaching — produced by planning capability
        label="Plan",
        icon="checklist",
        streaming_status="Planning",
        summarizer_name="draft_plan",
    ),
    ArtifactDefault(
        name="jedi_council_debate",
        description="A multi-LLM deliberation from the Jedi Council tool.",
        body="",  # tool-driven, not LLM-emitted
        label="Jedi Council",
        icon="chats",
        default_status="Complete",
        streaming_status="Deliberating",
        summarizer_name="jedi_council_debate",
    ),
    ArtifactDefault(
        name="draft_scheduled_task",
        description="A scheduled-task draft the user can review, edit, and save.",
        body=(
            "**Scheduled Task Draft:**\n"
            '`<draft_scheduled_task>{"name":"...","instructions":"...","scheduleKind":"ONCE",'
            '"runAt":"ISO","schedule":"0 9 * * 1-5","timezone":"America/New_York"}</draft_scheduled_task>`\n'
            "Required: name, instructions, scheduleKind.\n"
            "If `scheduleKind` is `ONCE`, include `runAt`.\n"
            "If `scheduleKind` is `RECURRING`, include `schedule` and `timezone`.\n"
            "Use this when the user should review, edit, and save an agent scheduled task that wakes "
            "this conversation later.\n"
            "Use `<draft_scheduled_task>` instead of `<draft_task>` whenever the request is for a future "
            "conversation follow-up, a specific future run time, or a recurring cadence.\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Scheduled Task",
        icon="schedule",
        actions={"scheduled": None, "deleted": None},
        streaming_status="Composing",
        summarizer_name="draft_scheduled_task",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="draft_slack_message",
        description="A Slack message draft the user can review and send/schedule.",
        body=(
            "**Slack Draft:**\n"
            "`<draft_slack_message><channel>...</channel><text>...</text><thread_ts>...</thread_ts>"
            "<scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at></draft_slack_message>`\n"
            "Required: channel, text. Optional: thread_ts, scheduled_at.\n"
            "Use `scheduled_at` only for scheduled Slack delivery and provide it as an absolute "
            "ISO 8601 datetime with `Z` or an explicit timezone offset.\n"
            "Use this when drafting a Slack message for user review/edit before sending or scheduling.\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Slack Message",
        icon="chat",
        actions={"sent": "sent_at", "scheduled": "scheduled_at"},
        streaming_status="Composing",
        summarizer_name="draft_slack_message",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="draft_task",
        description="A task draft the user can review, edit, and save.",
        body=(
            "**Task Draft:**\n"
            '`<draft_task>{"name":"...","description":"...","dueAt":"ISO",'
            '"assignees":[{"userId":"...","email":"..."}],'
            '"record":{"id":"...","name":"...","type":"account"}}</draft_task>`\n'
            "Required: name. Optional: description, dueAt, assignees, record.\n"
            "If `record` is included, `record.id` is required.\n"
            "The user can review, edit, and save the task.\n"
            "Use this only for a normal task the user or team should track.\n"
            "Do not use `<draft_task>` when the request is for the agent to wake this conversation "
            "later, follow up at a specific time, or run on a recurring cadence; use "
            "`<draft_scheduled_task>` instead.\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Task",
        icon="checklist",
        actions={"created": "created_at"},
        streaming_status="Composing",
        summarizer_name="draft_task",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="calendar",
        description="An interactive calendar view loaded from a tool result.",
        body="",  # cache-ref / tool-result driven — no LLM-emitted teaching needed
        label="Calendar",
        icon="calendar_month",
        default_status="Loaded",
        streaming_status="Loading",
        supports_streaming=False,
        display_mode="inline",
        summarizer_name="calendar",
    ),
    ArtifactDefault(
        name="records_table",
        description="A tabular view of CRM records loaded from a tool result.",
        body="",
        label="Records",
        icon="table",
        default_status="Loaded",
        streaming_status="Loading",
        supports_streaming=False,
        summarizer_name="records_table",
    ),
    ArtifactDefault(
        name="report",
        description="A standalone Markdown document the user can read, edit, and download.",
        body=(
            "**Report:**\n"
            "`<report><title>...</title><content>...markdown...</content></report>`\n"
            "Required: title, content.\n"
            "The `content` field is full Markdown — use headings, lists, tables, bold/italic, "
            "code blocks, and images via `![alt](url)`.\n"
            "Do NOT repeat the title as the first heading inside `content` — the title is already "
            "displayed separately above the document body.\n"
            "Do NOT use `<cite>`, `<mention>`, or any other XML tags inside report content — the "
            "report renderer only supports Markdown. For source references, use markdown links: "
            "`[Source Title](url)`.\n"
            "For charts, embed a fenced code block with language `chart` containing a JSON object: "
            '`{"type":"bar","series":[...],"categories":[...]}`.\n'
            "Use this when the user asks for a report, summary document, analysis, or any structured "
            "document meant for reading or export.\n"
            "Do not use this for short inline answers — use it only when the user wants a standalone "
            "document they can review, edit, and download.\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Report",
        icon="description",
        actions={"viewed": "viewed_at", "downloaded": "downloaded_at"},
        default_status="Ready",
        streaming_status="Writing",
        summarizer_name="report",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="slack_channel_history",
        description="Channel history loaded from a Slack tool result.",
        body=(
            "**Slack Channel History:**\n"
            '`<slack_channel_history ref="CACHE_ID" />` — use this after fetching channel history. '
            "When the tool result includes a `cache_id`, emit the self-closing ref tag. The system "
            "resolves the full payload automatically.\n"
            "For small uncached results, wrap the full JSON payload: "
            "`<slack_channel_history>{...}</slack_channel_history>`\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Slack Channel History",
        icon="chat",
        default_status="Loaded",
        streaming_status="Loading",
        summarizer_name="slack_channel_history",
        default_agents=[_MAIN_AGENT],
    ),
    ArtifactDefault(
        name="slack_thread_history",
        description="Thread replies loaded from a Slack tool result.",
        body=(
            "**Slack Thread History:**\n"
            '`<slack_thread_history ref="CACHE_ID" />` — use this after fetching thread replies. '
            "When the tool result includes a `cache_id`, emit the self-closing ref tag. The system "
            "resolves the full payload automatically.\n"
            "For small uncached results, wrap the full JSON payload: "
            "`<slack_thread_history>{...}</slack_thread_history>`\n"
            'To revise: add `id="art_xxx"` attribute.'
        ),
        label="Slack Thread History",
        icon="chat",
        default_status="Loaded",
        streaming_status="Loading",
        summarizer_name="slack_thread_history",
        default_agents=[_MAIN_AGENT],
    ),
]


def load_artifact_defaults() -> list[ArtifactDefault]:
    """Cache-ref tool registrations may add to the list at import time."""
    return list(_DEFAULTS_LIST)


def register_default(default: ArtifactDefault) -> None:
    """Add a default at import time (used by ``@tool(cache_ref=True)``)."""
    if any(d.name == default.name for d in _DEFAULTS_LIST):
        return
    _DEFAULTS_LIST.append(default)


def _ensure_summarizer(name: str | None) -> Any:
    """Imported by code that runs the artifact pipeline at runtime."""
    from framework.artifacts.summarizers import get_summarizer

    return get_summarizer(name)


__all__ = [
    "ArtifactDefault",
    "artifact_id_for",
    "load_artifact_defaults",
    "register_default",
]
