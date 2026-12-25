"""Ids and labels of the conversation parts a goal writes (split from GoalService for ORG-1/module-size)."""

from __future__ import annotations

from datetime import datetime

from agentflow_core.goals.store import goal_transition_part_id_prefix


def goal_completed_part_id(goal_id: str) -> str:
    return f"goal_completed_{goal_id}"


def goal_transition_part_id(goal_id: str, event_sequence: int) -> str:
    """Derive one durable part id per appended goal event.

    ``goal_events.sequence`` is unique and monotonic per goal, so a replayed
    transition rewrites its own row with identical bytes instead of appending a
    duplicate. That is what keeps a rebuilt history byte-stable.
    """
    return f"{goal_transition_part_id_prefix(goal_id)}{event_sequence}"


def goal_duration_seconds(started_at: datetime, ended_at: datetime) -> int:
    return max(0, int((ended_at - started_at).total_seconds()))


def _pluralize_count(value: int, unit: str) -> str:
    suffix = "" if value == 1 else "s"
    return f"{value} {unit}{suffix}"


def goal_duration_label(duration_seconds: int) -> str:
    if duration_seconds < 60:
        return "under 1 minute"
    minutes = duration_seconds // 60
    if minutes < 60:
        return _pluralize_count(minutes, "minute")
    hours = minutes // 60
    remaining_minutes = minutes % 60
    if hours < 24:
        if remaining_minutes:
            return f"{_pluralize_count(hours, 'hour')} {_pluralize_count(remaining_minutes, 'minute')}"
        return _pluralize_count(hours, "hour")
    days = hours // 24
    remaining_hours = hours % 24
    if remaining_hours:
        return f"{_pluralize_count(days, 'day')} {_pluralize_count(remaining_hours, 'hour')}"
    return _pluralize_count(days, "day")
