"""Typed state models for framework-shipped artifacts."""

from __future__ import annotations

from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict

DraftAgentAutomationStatus: TypeAlias = Literal["draft", "active", "paused", "deleted"]


class DraftAgentAutomationState(BaseModel):
    """Runtime state for ``draft_agent_automation`` artifacts."""

    model_config = ConfigDict(extra="forbid")

    automation_id: str | None = None
    status: DraftAgentAutomationStatus = "draft"
    automation_created: bool = False
    automation_creating: bool = False
    automation_creating_at: str | None = None
    automation_create_failed_at: str | None = None
    deleted: bool = False
    active: bool = False
    trigger_id: str | None = None
    next_run_at: str | None = None
    route: str | None = None
    backend_status: str | None = None
    active_version: int | None = None

    @classmethod
    def from_artifact(cls, artifact: Any) -> DraftAgentAutomationState:
        state = artifact.state if isinstance(artifact.state, dict) else {}
        return cls.model_validate(state)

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


__all__ = ["DraftAgentAutomationState"]
