"""Artifact registration for ``draft_task``."""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework.artifacts import artifact


@artifact(
    type="draft_task",
    label="Task",
    icon="checklist",
    agent=MAIN_AGENT_NAME,
    actions={"created": "created_at"},
    streaming_status="Composing",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """
    **Task Draft:**
    `<draft_task>{"name":"...","description":"...","dueAt":"ISO","assignees":[{"userId":"...","email":"..."}],"record":{"id":"...","name":"...","type":"account"}}</draft_task>`
    Required: name. Optional: description, dueAt, assignees, record.
    If `record` is included, `record.id` is required.
    The user can review, edit, and save the task.
    Use this only for a normal task the user or team should track.
    Do not use `<draft_task>` when the request is for the agent to wake this conversation later, follow up at a specific time, or run on a recurring cadence; use `<draft_scheduled_task>` instead.
    To revise: add `id="art_xxx"` attribute.
    """
    assignees = content.get("assignees") or []
    desc = content.get("description")
    return {
        "name": content.get("name", "?"),
        "due_at": content.get("dueAt") or None,
        "assignee_count": len(assignees) if isinstance(assignees, list) else 0,
        "description_preview": desc[:200] if isinstance(desc, str) else None,
    }
