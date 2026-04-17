"""Artifact registration for ``draft_scheduled_task``."""

from __future__ import annotations

from typing import Any

from config.settings import MAIN_AGENT_NAME
from framework.artifacts import artifact


@artifact(
    type="draft_scheduled_task",
    label="Scheduled Task",
    icon="schedule",
    agent=MAIN_AGENT_NAME,
    actions={"scheduled": None, "deleted": None},
    streaming_status="Composing",
)
def summarize(content: dict[str, Any], _type: str) -> dict[str, Any]:
    """
    **Scheduled Task Draft:**
    `<draft_scheduled_task>{"name":"...","instructions":"...","scheduleKind":"ONCE","runAt":"ISO","schedule":"0 9 * * 1-5","timezone":"America/New_York"}</draft_scheduled_task>`
    Required: name, instructions, scheduleKind.
    If `scheduleKind` is `ONCE`, include `runAt`.
    If `scheduleKind` is `RECURRING`, include `schedule` and `timezone`.
    Use this when the user should review, edit, and save an agent scheduled task that wakes this conversation later.
    Use `<draft_scheduled_task>` instead of `<draft_task>` whenever the request is for a future conversation follow-up, a specific future run time, or a recurring cadence.
    To revise: add `id="art_xxx"` attribute.
    """
    return {
        "name": content.get("name", "?"),
        "schedule_kind": content.get("scheduleKind", "?"),
        "run_at": content.get("runAt"),
        "schedule": content.get("schedule"),
        "timezone": content.get("timezone"),
    }
