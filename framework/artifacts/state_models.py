"""Typed state models for framework-shipped artifacts."""

from __future__ import annotations

from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr, ValidationInfo, field_validator

ArtifactStreamStatus: TypeAlias = Literal["in_progress", "executing", "complete", "error", "cancelled"]
AutomationSyncStatus: TypeAlias = Literal["unknown", "syncing", "synced", "error"]


def _validate_optional_state_id(value: str | None, info: ValidationInfo) -> str | None:
    if value is None:
        return None
    if not value:
        raise ValueError(f"{info.field_name} cannot be blank")
    if value != value.strip():
        raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
    return value


class AutomationArtifactState(BaseModel):
    """Runtime state for backend-owned ``automation`` artifacts."""

    model_config = ConfigDict(extra="forbid")

    last_operation: StrictStr | None = None
    last_operation_at: StrictStr | None = None
    launched: StrictBool = False
    paused: StrictBool = False
    deleted: StrictBool = False
    sync_status: AutomationSyncStatus = "unknown"
    last_error: StrictStr | None = None

    @field_validator("last_operation", "last_operation_at")
    @classmethod
    def _validate_optional_id(cls, value: str | None, info: ValidationInfo) -> str | None:
        return _validate_optional_state_id(value, info)

    @field_validator("last_error")
    @classmethod
    def _normalize_last_error(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return value

    def to_delta(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


__all__ = [
    "ArtifactStreamStatus",
    "AutomationArtifactState",
]
