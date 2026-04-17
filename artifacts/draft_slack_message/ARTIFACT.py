"""Artifact registration for ``draft_slack_message``."""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework.artifacts import artifact


@artifact(
    type="draft_slack_message",
    label="Slack Message",
    icon="chat",
    agent=MAIN_AGENT_NAME,
    actions={"sent": "sent_at", "scheduled": "scheduled_at"},
    streaming_status="Composing",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """
    **Slack Draft:**
    `<draft_slack_message><channel>...</channel><text>...</text><thread_ts>...</thread_ts><scheduled_at>2026-03-07T14:30:00-05:00</scheduled_at></draft_slack_message>`
    Required: channel, text. Optional: thread_ts, scheduled_at.
    Use `scheduled_at` only for scheduled Slack delivery and provide it as an absolute ISO 8601 datetime with `Z` or an explicit timezone offset.
    Use this when drafting a Slack message for user review/edit before sending or scheduling.
    To revise: add `id="art_xxx"` attribute.
    """
    text = content.get("text") or ""
    return {
        "channel": content.get("channel", "?"),
        "thread_ts": content.get("thread_ts") or None,
        "scheduled_at": content.get("scheduled_at") or None,
        "text_preview": text[:200] if isinstance(text, str) else "",
    }
