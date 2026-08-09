from typing import Any

from pydantic import BaseModel, ConfigDict

from framework.artifacts import StateAction, artifact
from framework.artifacts.message_attachments import MessageAttachmentContent


class DraftSlackMessageContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str
    text: str
    thread_ts: str | None = None
    scheduled_at: str | None = None
    attachments: list[MessageAttachmentContent] | None = None


@artifact(
    artifact_type="draft_slack_message",
    label="Slack Message",
    icon="chat",
    actions={
        "sent": StateAction(timestamp_key="sent_at"),
        "scheduled": StateAction(timestamp_key="scheduled_at"),
    },
    content_schema=DraftSlackMessageContent,
    requires_review=True,
    review_resolves_on=["sent", "scheduled"],
    in_progress_status="Composing",
    display_mode="panel",
    new_agent_order=50,
    description="A Slack message draft the user can review and send or schedule. Emit <draft_slack_message> when drafting a Slack message for review; load the spec for the channel, threading, and scheduling fields.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Slack Draft:**
    `<draft_slack_message><channel>...</channel><text>...</text><thread_ts>...</thread_ts><scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at><attachments>[{"file_id":"...","name":"..."}]</attachments></draft_slack_message>`
    Required: channel, text. Optional: thread_ts, scheduled_at, attachments.
    Use `scheduled_at` only for scheduled Slack delivery and provide it as an absolute ISO 8601 datetime with `Z` or an explicit timezone offset.
    Use this when drafting a Slack message for user review/edit before sending or scheduling.
    Preferred attachments format: `<attachments>[{"file_id":"...","name":"..."}]</attachments>`; fallback: comma-separated names.
    To attach a self-generated report, magazine, or cached query result, first call `save_as_file(ref="art_xxx", format=...)` — the artifact's system-event hint names its valid formats — to get a `file_id`, then include `{"file_id": <returned>, "name": <returned>}` in the attachments array.
    Or use the short form `{"art_id": "art_xxx", "format": "docx"}` — the system auto-materializes it server-side.
    To revise: add `id="art_xxx"` attribute.
    """
    text = content.get("text") or ""
    channel = content.get("channel") or "?"
    text_preview = text[:200] if isinstance(text, str) else ""
    return {
        "title": f"Slack · {channel}",
        "subtitle": text_preview[:80] if text_preview else None,
        "channel": channel,
        "thread_ts": content.get("thread_ts") or None,
        "scheduled_at": content.get("scheduled_at") or None,
        "text_preview": text_preview,
    }
