"""
Centralized artifact summarizer registry.

Each artifact type has a summarizer ``(content, type) -> dict`` that extracts
preview fields for the context writer, streaming middleware, and cache-ref
expansion. Summarizers are registered by name; the ``artifacts.summarizer_name``
column on each row points to the function to invoke.

Framework-shipped summarizers live below (registered via
``@register_summarizer``). Cache-ref tool decorators register their summarizers
into the same dict from ``framework.decorators.tool._register_cache_ref_artifact``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

Summarizer = Callable[[dict[str, Any], str], dict[str, Any]]

_SUMMARIZERS: dict[str, Summarizer] = {}


def register_summarizer(name: str) -> Callable[[Summarizer], Summarizer]:
    """Decorator. Adds ``fn`` to the lookup keyed on ``name``."""

    def decorator(fn: Summarizer) -> Summarizer:
        _SUMMARIZERS[name] = fn
        return fn

    return decorator


def get_summarizer(name: str | None) -> Summarizer:
    """Look up a summarizer; falls back to passthrough if unknown."""
    if name and name in _SUMMARIZERS:
        return _SUMMARIZERS[name]
    return _passthrough


def _passthrough(content: dict[str, Any], _type: str) -> dict[str, Any]:
    return content


# ---------------------------------------------------------------------------
# Framework-shipped summarizers.
# ---------------------------------------------------------------------------


@register_summarizer("draft_email")
def _draft_email(content: dict[str, Any], _type: str) -> dict[str, Any]:
    body = content.get("body") or ""
    return {
        "to": content.get("to", "?"),
        "cc": content.get("cc") or None,
        "bcc": content.get("bcc") or None,
        "subject": content.get("subject", "?"),
        "body_preview": body[:200] if isinstance(body, str) else "",
    }


@register_summarizer("draft_meeting_invite")
def _draft_meeting_invite(content: dict[str, Any], _type: str) -> dict[str, Any]:
    desc = content.get("description")
    return {
        "name": content.get("name", "?"),
        "start": content.get("startDateTime", "?"),
        "end": content.get("endDateTime"),
        "attendees": content.get("attendees"),
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }


@register_summarizer("draft_plan")
def _draft_plan(content: dict[str, Any], _type: str) -> dict[str, Any]:
    steps = content.get("steps", [])
    return {
        "title": content.get("title") or content.get("original_query", "?"),
        "step_count": len(steps),
        "step_names": [s.get("content", "?") for s in steps if isinstance(s, dict)][:5],
    }


@register_summarizer("draft_scheduled_task")
def _draft_scheduled_task(content: dict[str, Any], _type: str) -> dict[str, Any]:
    return {
        "name": content.get("name", "?"),
        "schedule_kind": content.get("scheduleKind", "?"),
        "run_at": content.get("runAt"),
        "schedule": content.get("schedule"),
        "timezone": content.get("timezone"),
    }


@register_summarizer("draft_slack_message")
def _draft_slack_message(content: dict[str, Any], _type: str) -> dict[str, Any]:
    text = content.get("text") or ""
    return {
        "channel": content.get("channel", "?"),
        "thread_ts": content.get("thread_ts") or None,
        "scheduled_at": content.get("scheduled_at") or None,
        "text_preview": text[:200] if isinstance(text, str) else "",
    }


@register_summarizer("draft_task")
def _draft_task(content: dict[str, Any], _type: str) -> dict[str, Any]:
    assignees = content.get("assignees") or []
    desc = content.get("description")
    return {
        "name": content.get("name", "?"),
        "due_at": content.get("dueAt") or None,
        "assignee_count": len(assignees) if isinstance(assignees, list) else 0,
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }


@register_summarizer("calendar")
def _calendar(content: dict[str, Any], _type: str) -> dict[str, Any]:
    meetings = content.get("meetings") or content.get("items") or []
    return {
        "meeting_count": len(meetings) if isinstance(meetings, list) else 0,
        "view": content.get("view"),
        "start_date": content.get("start_date"),
        "end_date": content.get("end_date"),
    }


@register_summarizer("records_table")
def _records_table(result: dict[str, Any], _type: str) -> dict[str, Any]:
    from framework.tools.result_summarizers import _summarize_record_list

    summary = _summarize_record_list(result, "records")
    if "counts_by_object" in result:
        summary["counts_by_type"] = result["counts_by_object"]
    if "pagination" in result:
        summary["pagination"] = result["pagination"]
    return summary


@register_summarizer("report")
def _report(content: dict[str, Any], _type: str) -> dict[str, Any]:
    body = content.get("content") or ""
    return {
        "title": content.get("title", "?"),
        "content_preview": body[:200] if isinstance(body, str) else "",
    }


@register_summarizer("jedi_council_debate")
def _jedi_council_debate(content: dict[str, Any], _type: str) -> dict[str, Any]:
    cast = content.get("cast") or []
    turns = content.get("turns") or []
    synthesis = content.get("synthesis") or ""
    return {
        "question": content.get("question", "?"),
        "council_names": [j.get("name") for j in cast if isinstance(j, dict)],
        "turn_count": len(turns),
        "phase": content.get("phase"),
        "synthesis_preview": synthesis[:240] if isinstance(synthesis, str) else "",
    }


@register_summarizer("slack_channel_history")
def _slack_channel_history(result: dict[str, Any], _type: str) -> dict[str, Any]:
    items = result.get("messages", [])
    return {
        "total": len(items),
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
        "preview": items[:3],
    }


@register_summarizer("slack_thread_history")
def _slack_thread_history(result: dict[str, Any], _type: str) -> dict[str, Any]:
    items = result.get("messages", [])
    return {
        "total": len(items),
        "has_more": result.get("has_more", False),
        "next_cursor": result.get("next_cursor"),
        "preview": items[:3],
    }


__all__ = ["Summarizer", "get_summarizer", "register_summarizer"]
