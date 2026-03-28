"""
Artifact type registrations.

Each ``@artifact``-decorated function is a summary builder for one artifact
type.  Importing this module triggers registration in ``ARTIFACTS``.

Default: return the full content formatted as a readable string.
Large-data types (slack history, records tables): return a compact summary.
"""

from __future__ import annotations

import json
from typing import Any

from framework.artifacts.artifact import artifact


def _format_content(content: dict[str, Any], exclude: set[str] | None = None) -> str:
    """Format an artifact's content dict as a compact readable string."""
    filtered = {k: v for k, v in content.items() if v is not None and k not in (exclude or set())}
    if not filtered:
        return ""
    return json.dumps(filtered, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Action artifacts (user-editable drafts with state transitions)
# ---------------------------------------------------------------------------


@artifact(type="draft_email", actions={"sent": "sent_at"})
def summarize_draft_email(content: dict[str, Any], state: dict[str, Any]) -> str:
    to = content.get("to", "?")
    subject = content.get("subject", "?")
    body = content.get("body", "")
    snippet = body[:200] if len(body) > 200 else body
    return f'Email to {to} re: "{subject}"\n{snippet}'


@artifact(type="draft_meeting_invite", actions={"scheduled": "scheduled_at"})
def summarize_draft_meeting(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_slack_message", actions={"sent": "sent_at", "scheduled": "scheduled_at"})
def summarize_draft_slack(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_task", actions={"created": "created_at"})
def summarize_draft_task(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_scheduled_task", actions={"scheduled": None, "deleted": None})
def summarize_draft_scheduled_task(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_plan")
def summarize_draft_plan(content: dict[str, Any], state: dict[str, Any]) -> str:
    steps = content.get("steps", [])
    title = content.get("title") or (steps[0].get("name", "?") if steps else "?")
    step_names = [s.get("name", "?") for s in steps if isinstance(s, dict)]
    return f'Plan: "{title}" — steps: {", ".join(step_names)}'


# ---------------------------------------------------------------------------
# Communication history (can be large — summarize)
# ---------------------------------------------------------------------------


@artifact(type="slack_channel_history", default_status="loaded")
def summarize_slack_channel(content: dict[str, Any], state: dict[str, Any]) -> str:
    channel = content.get("channel_name") or content.get("channel_id", "?")
    messages = content.get("messages", [])
    return f"Slack history: #{channel} ({len(messages)} messages)"


@artifact(type="slack_thread_history", default_status="loaded")
def summarize_slack_thread(content: dict[str, Any], state: dict[str, Any]) -> str:
    channel = content.get("channel_name") or content.get("channel_id", "?")
    messages = content.get("messages", [])
    return f"Slack thread in #{channel} ({len(messages)} messages)"


# ---------------------------------------------------------------------------
# Account intelligence (content is typically compact — return full output)
# ---------------------------------------------------------------------------


@artifact(type="account_summary", default_status="rendered")
def summarize_account_summary(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="account_health", default_status="rendered")
def summarize_account_health(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="account_recommendations", default_status="rendered")
def summarize_account_recommendations(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="company_news", default_status="rendered")
def summarize_company_news(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


# ---------------------------------------------------------------------------
# Data display (can be large — summarize)
# ---------------------------------------------------------------------------


@artifact(type="records_table", default_status="loaded")
def summarize_records_table(content: dict[str, Any], state: dict[str, Any]) -> str:
    object_type = content.get("object_type", "?")
    records = content.get("records", [])
    return f"Records table: {object_type} ({len(records)} records)"
