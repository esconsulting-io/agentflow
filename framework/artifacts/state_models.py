"""Typed state models for framework-shipped artifacts."""

from __future__ import annotations

from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr, ValidationInfo, field_validator

DraftAgentAutomationStatus: TypeAlias = Literal["draft", "active", "paused", "deleted"]
ArtifactStreamStatus: TypeAlias = Literal["in_progress", "executing", "complete", "error", "cancelled"]


def _validate_optional_state_id(value: str | None, info: ValidationInfo) -> str | None:
    if value is None:
        return None
    if not value:
        raise ValueError(f"{info.field_name} cannot be blank")
    if value != value.strip():
        raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
    return value


class DraftAgentAutomationState(BaseModel):
    """Runtime state for ``draft_agent_automation`` artifacts."""

    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    progress_phase: StrictStr | None = None
    status_label: StrictStr | None = None
    failure_reason: StrictStr | None = None
    automation_id: StrictStr | None = None
    status: DraftAgentAutomationStatus = "draft"
    automation_created: StrictBool = False
    automation_creating: StrictBool = False
    automation_creating_at: StrictStr | None = None
    automation_create_failed_at: StrictStr | None = None
    deleted: StrictBool = False
    active: StrictBool = False
    trigger_id: StrictStr | None = None
    next_run_at: StrictStr | None = None
    route: StrictStr | None = None
    backend_status: StrictStr | None = None
    active_version: StrictInt | None = None
    source_cache_id: StrictStr | None = None

    @field_validator("automation_id", "trigger_id")
    @classmethod
    def _validate_ids(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _validate_optional_state_id(value, info)

    @classmethod
    def from_artifact(cls, artifact: Any) -> DraftAgentAutomationState:
        return cls.model_validate(artifact.state)

    @classmethod
    def from_record(cls, record: Any) -> DraftAgentAutomationState:
        status: DraftAgentAutomationStatus = "active" if record.active else "paused"
        return cls(
            automation_id=record.automation_id,
            status=status,
            automation_created=True,
            deleted=False,
            active=record.active,
            trigger_id=record.trigger_id,
            next_run_at=record.next_run_at,
            route=record.route,
            backend_status=record.backend_status,
            active_version=record.active_version,
        )

    @classmethod
    def deleted_state(cls) -> DraftAgentAutomationState:
        return cls(status="deleted", automation_created=False, deleted=True, active=False)

    def to_delta(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class DraftScheduledTaskState(BaseModel):
    """Runtime state for ``draft_scheduled_task`` artifacts."""

    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    progress_phase: StrictStr | None = None
    status_label: StrictStr | None = None
    failure_reason: StrictStr | None = None
    scheduled: StrictBool = False
    deleted: StrictBool = False
    active: StrictBool = False
    task_uuid: StrictStr | None = None
    last_run_at: StrictStr | None = None
    next_run_at: StrictStr | None = None
    last_error: StrictStr | None = None
    schedule_kind: Literal["ONCE", "RECURRING"] | None = None
    backend_updated_at: StrictStr | None = None
    saving: StrictBool = False
    saving_at: StrictStr | None = None
    save_failed_at: StrictStr | None = None
    source_cache_id: StrictStr | None = None

    @field_validator("task_uuid")
    @classmethod
    def _validate_task_uuid(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _validate_optional_state_id(value, info)

    @classmethod
    def from_artifact(cls, artifact: Any) -> DraftScheduledTaskState:
        return cls.model_validate(artifact.state)

    def to_delta(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


__all__ = ["ArtifactStreamStatus", "DraftAgentAutomationState", "DraftScheduledTaskState"]
