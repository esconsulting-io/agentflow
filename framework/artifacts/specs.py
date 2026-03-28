"""
Artifact type registrations.

Each ``@artifact``-decorated function is a summary builder for one artifact
type.  Importing this module triggers registration in ``ARTIFACTS``.
"""

from __future__ import annotations

from typing import Any

from framework.artifacts.artifact import artifact


# ---------------------------------------------------------------------------
# Action artifacts (user-editable drafts with state transitions)
# ---------------------------------------------------------------------------


@artifact(type="draft_email", actions={"sent": "sent_at"})
def summarize_draft_email(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Email to {content.get("to", "?")} re: "{content.get("subject", "?")}"'


@artifact(type="draft_meeting_invite", actions={"scheduled": "scheduled_at"})
def summarize_draft_meeting(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Meeting "{content.get("name", "?")}" on {content.get("startDateTime", "?")}'


@artifact(type="draft_slack_message", actions={"sent": "sent_at", "scheduled": "scheduled_at"})
def summarize_draft_slack(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Slack message to #{content.get("channel", "?")}'


@artifact(type="draft_task", actions={"created": "created_at"})
def summarize_draft_task(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Task: "{content.get("name", "?")}"'


@artifact(type="draft_scheduled_task", actions={"scheduled": None, "deleted": None})
def summarize_draft_scheduled_task(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Scheduled task: "{content.get("name", "?")}" ({content.get("scheduleKind", "?")})'


@artifact(type="draft_plan")
def summarize_draft_plan(content: dict[str, Any], state: dict[str, Any]) -> str:
    steps = content.get("steps", [])
    title = content.get("title") or (steps[0].get("name", "?") if steps else "?")
    return f'Plan: "{title}" ({len(steps)} steps)'


# ---------------------------------------------------------------------------
# Communication history
# ---------------------------------------------------------------------------


@artifact(type="slack_channel_history", default_status="loaded")
def summarize_slack_channel(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Slack history: #{content.get("channel_name") or content.get("channel_id", "?")}'


@artifact(type="slack_thread_history", default_status="loaded")
def summarize_slack_thread(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Slack thread: #{content.get("channel_name") or content.get("channel_id", "?")}'


# ---------------------------------------------------------------------------
# Account intelligence (display-only, enrichable)
# ---------------------------------------------------------------------------


@artifact(type="account_summary", default_status="rendered", enrichable=True)
def summarize_account_summary(content: dict[str, Any], state: dict[str, Any]) -> str:
    return state.get("runtime_summary") or f'Account summary for {content.get("account_id", "?")}'


@artifact(type="account_health", default_status="rendered", enrichable=True)
def summarize_account_health(content: dict[str, Any], state: dict[str, Any]) -> str:
    return state.get("runtime_summary") or f'Account health for {content.get("account_id", "?")}'


@artifact(type="account_recommendations", default_status="rendered", enrichable=True)
def summarize_account_recommendations(content: dict[str, Any], state: dict[str, Any]) -> str:
    return state.get("runtime_summary") or f'Recommendations for {content.get("account_id", "?")}'


@artifact(type="company_news", default_status="rendered", enrichable=True)
def summarize_company_news(content: dict[str, Any], state: dict[str, Any]) -> str:
    return state.get("runtime_summary") or f'Company news for {content.get("account_id", "?")}'


# ---------------------------------------------------------------------------
# Data display
# ---------------------------------------------------------------------------


@artifact(type="records_table", default_status="loaded")
def summarize_records_table(content: dict[str, Any], state: dict[str, Any]) -> str:
    return f'Records table: {content.get("object_type", "?")}'
