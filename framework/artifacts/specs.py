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


def _format_content(content: dict[str, Any]) -> str:
    """Format an artifact's content dict as a compact readable string."""
    filtered = {k: v for k, v in content.items() if v is not None}
    if not filtered:
        return ""
    return json.dumps(filtered, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# Action artifacts (user-editable drafts with state transitions)
# ---------------------------------------------------------------------------


@artifact(type="draft_email", label="Email", actions={"sent": "sent_at"})
def _email(content: dict[str, Any], state: dict[str, Any]) -> str:
    to = content.get("to", "?")
    subject = content.get("subject", "?")
    body = content.get("body", "")
    snippet = body[:200] if len(body) > 200 else body
    return f'Email to {to} re: "{subject}"\n{snippet}'


@artifact(type="draft_meeting_invite", label="Meeting Invitation", actions={"scheduled": "scheduled_at"})
def _meeting_invite(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_slack_message", label="Slack Message", actions={"sent": "sent_at", "scheduled": "scheduled_at"})
def _slack_message(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_task", label="Task", actions={"created": "created_at"})
def _task(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_scheduled_task", label="Scheduled Task", actions={"scheduled": None, "deleted": None})
def _scheduled_task(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="draft_plan", label="Plan")
def _plan(content: dict[str, Any], state: dict[str, Any]) -> str:
    steps = content.get("steps", [])
    title = content.get("title") or (steps[0].get("name", "?") if steps else "?")
    step_names = [s.get("name", "?") for s in steps if isinstance(s, dict)]
    return f'Plan: "{title}" — steps: {", ".join(step_names)}'


# ---------------------------------------------------------------------------
# Communication history (can be large — summarize)
# ---------------------------------------------------------------------------


@artifact(type="slack_channel_history", label="Slack Channel History", default_status="loaded")
def _slack_channel(content: dict[str, Any], state: dict[str, Any]) -> str:
    channel = content.get("channel_name") or content.get("channel_id", "?")
    messages = content.get("messages", [])
    return f"Slack history: #{channel} ({len(messages)} messages)"


@artifact(type="slack_thread_history", label="Slack Thread History", default_status="loaded")
def _slack_thread(content: dict[str, Any], state: dict[str, Any]) -> str:
    channel = content.get("channel_name") or content.get("channel_id", "?")
    messages = content.get("messages", [])
    return f"Slack thread in #{channel} ({len(messages)} messages)"


# ---------------------------------------------------------------------------
# Account intelligence (content is typically compact — return full output)
# ---------------------------------------------------------------------------


@artifact(type="account_summary", label="Account Summary", default_status="rendered")
def _account_summary(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="account_health", label="Account Health", default_status="rendered")
def _account_health(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="account_recommendations", label="Recommendations", default_status="rendered")
def _account_recommendations(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


@artifact(type="company_news", label="Company News", default_status="rendered")
def _company_news(content: dict[str, Any], state: dict[str, Any]) -> str:
    return _format_content(content)


# ---------------------------------------------------------------------------
# Data display (can be large — summarize)
# ---------------------------------------------------------------------------


@artifact(type="records_table", label="Records", default_status="loaded")
def _records_table(content: dict[str, Any], state: dict[str, Any]) -> str:
    object_type = content.get("object_type", "?")
    records = content.get("records", [])
    return f"Records table: {object_type} ({len(records)} records)"
