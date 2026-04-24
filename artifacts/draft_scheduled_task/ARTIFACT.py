from typing import Any

from framework.artifacts import StateAction, artifact


@artifact(
    type="draft_scheduled_task",
    label="Scheduled Task",
    icon="schedule",
    actions={"scheduled": StateAction(), "deleted": StateAction()},
    streaming_status="Composing",
    description="A scheduled-task draft the user can review, edit, and save.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """**Scheduled Task Draft:**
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
