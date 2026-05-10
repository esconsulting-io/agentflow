from typing import Any

from framework.artifacts import StateAction, artifact


@artifact(
    artifact_type="draft_slack_message",
    label="Slack Message",
    icon="chat",
    actions={
        "sent": StateAction(timestamp_key="sent_at"),
        "scheduled": StateAction(timestamp_key="scheduled_at"),
    },
    requires_review=True,
    review_resolves_on=["sent", "scheduled"],
    in_progress_status="Composing",
    display_mode="canvas",
    description="A Slack message draft the user can review and send/schedule.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Slack Draft:**
    `<draft_slack_message><channel>...</channel><text>...</text><thread_ts>...</thread_ts><scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at></draft_slack_message>`
    Required: channel, text. Optional: thread_ts, scheduled_at.
    Use `scheduled_at` only for scheduled Slack delivery and provide it as an absolute ISO 8601 datetime with `Z` or an explicit timezone offset.
    Use this when drafting a Slack message for user review/edit before sending or scheduling.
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
