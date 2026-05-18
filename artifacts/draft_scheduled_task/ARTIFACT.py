from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from framework.artifacts import StateAction, artifact


class DraftScheduledTaskContent(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None = Field(default=None, description="Scheduled task title.")
    instructions: str | None = Field(default=None, description="Instructions to run when the task wakes.")
    scheduleKind: Literal["ONCE", "RECURRING"] | None = Field(
        default=None,
        description="One-time or recurring schedule type.",
    )
    runAt: str | None = Field(default=None, description="ISO datetime for ONCE schedules.")
    schedule: str | None = Field(default=None, description="Cron expression for RECURRING schedules.")
    timezone: str | None = Field(default=None, description="IANA timezone for recurring schedules.")

    @field_validator("scheduleKind", mode="before")
    @classmethod
    def _normalize_schedule_kind(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value


@artifact(
    artifact_type="draft_scheduled_task",
    label="Scheduled Task",
    icon="schedule",
    actions={"scheduled": StateAction(), "deleted": StateAction()},
    content_schema=DraftScheduledTaskContent,
    backend_actions=("upsert", "pause", "resume", "delete"),
    requires_review=True,
    review_resolves_on=["scheduled", "deleted"],
    in_progress_status="Composing",
    description="A scheduled-task draft the user can review, edit, and save.",
    agent=["MainAgent", "AtScaleAgent"],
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
    name = content.get("name") or "Untitled scheduled task"
    schedule_kind = content.get("scheduleKind") or "?"
    run_at = content.get("runAt")
    schedule = content.get("schedule")
    if schedule_kind == "ONCE":
        subtitle = f"Runs {run_at}" if run_at else "One-time"
    elif schedule_kind == "RECURRING":
        subtitle = f"Recurring · {schedule}" if schedule else "Recurring"
    else:
        subtitle = "Schedule pending"
    return {
        "title": name,
        "subtitle": subtitle,
        "name": name,
        "schedule_kind": schedule_kind,
        "run_at": run_at,
        "schedule": schedule,
        "timezone": content.get("timezone"),
    }
