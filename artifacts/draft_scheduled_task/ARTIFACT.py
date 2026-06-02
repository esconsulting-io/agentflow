from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from framework.artifacts import StateAction, artifact
from framework.artifacts.state_models import DraftScheduledTaskState


class DraftScheduledTaskContent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Scheduled task title.")
    instructions: str = Field(description="Instructions to run when the task wakes.")
    scheduleKind: Literal["ONCE", "RECURRING"] = Field(description="One-time or recurring schedule type.")
    runAt: str | None = Field(default=None, description="ISO datetime for ONCE schedules.")
    schedule: str | None = Field(default=None, description="Cron expression for RECURRING schedules.")
    timezone: str | None = Field(default=None, description="IANA timezone for recurring schedules.")

    @field_validator("name", "instructions", "runAt", "schedule", "timezone")
    @classmethod
    def _reject_blank_or_padded_text(cls, value: str | None, info) -> str | None:
        if value is None:
            return value
        if not value or not value.strip():
            raise ValueError(f"{info.field_name} cannot be blank")
        if value != value.strip():
            raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value

    @field_validator("runAt")
    @classmethod
    def _validate_run_at(cls, value: str | None) -> str | None:
        if value is None:
            return value
        from datetime import datetime

        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("runAt must be an ISO datetime") from exc
        if parsed.tzinfo is None:
            raise ValueError("runAt must include a timezone")
        return value

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("timezone must be an IANA timezone") from exc
        return value

    @model_validator(mode="after")
    def _require_kind_specific_schedule(self) -> "DraftScheduledTaskContent":
        if self.scheduleKind == "ONCE" and self.runAt is None:
            raise ValueError("runAt is required when scheduleKind is ONCE")
        if self.scheduleKind == "RECURRING" and (self.schedule is None or self.timezone is None):
            raise ValueError("schedule and timezone are required when scheduleKind is RECURRING")
        return self


@artifact(
    artifact_type="draft_scheduled_task",
    label="Scheduled Task",
    icon="schedule",
    actions={"scheduled": StateAction(), "deleted": StateAction()},
    content_schema=DraftScheduledTaskContent,
    state_schema=DraftScheduledTaskState,
    backend_actions=("upsert", "pause", "resume", "delete"),
    requires_review=True,
    review_resolves_on=["scheduled", "deleted"],
    in_progress_status="Composing",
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
