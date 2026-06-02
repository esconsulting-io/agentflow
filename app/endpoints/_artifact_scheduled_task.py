"""Scheduled-task artifact endpoint helpers.

Holds the mutation constants, request/response models, and control flow for
the upsert / toggle / delete endpoints that act on ``draft_scheduled_task``
artifacts. ``app/endpoints/artifacts.py`` keeps the ``@router.post``
signatures (so FastAPI's dependency injection remains on the surface) and
delegates each body to the ``upsert_scheduled_task`` / ``toggle_scheduled_task``
/ ``delete_scheduled_task`` coroutines here.

The ``require_artifact`` callback is injected from artifacts.py to avoid a
circular import while keeping artifact lookup as a single source of truth.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.endpoints._artifact_action_helpers import (
    InvalidBackendPayload,
    RequireArtifact,
    apply_artifact_state_delta_if_matches as _apply_state_delta_if_matches,
    backend_action_event,
)
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.artifacts.state_models import DraftScheduledTaskState
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()
_SCHEDULED_TASK_LABEL = "Scheduled Task"

# ---------------------------------------------------------------------------
# GraphQL mutation constants.
# ---------------------------------------------------------------------------


UPSERT_AGENT_SCHEDULED_TASK_MUTATION = """
mutation UpsertAgentScheduledTask($input: UpsertAgentScheduledTaskInput!) {
  upsertAgentScheduledTask(input: $input) {
    uuid
    name
    instructions
    scheduleKind
    runAt
    schedule
    timezone
    active
    lastRunAt
    nextRunAt
    lastError
    updatedAt
  }
}
"""

TOGGLE_AGENT_SCHEDULED_TASK_ACTIVE_MUTATION = """
mutation ToggleAgentScheduledTaskActive($uuid: ID!, $active: Boolean!) {
  toggleAgentScheduledTaskActive(uuid: $uuid, active: $active) {
    uuid
    name
    instructions
    scheduleKind
    runAt
    schedule
    timezone
    active
    lastRunAt
    nextRunAt
    lastError
    updatedAt
  }
}
"""

DELETE_AGENT_SCHEDULED_TASK_MUTATION = """
mutation DeleteAgentScheduledTask($uuid: ID!) {
  deleteAgentScheduledTask(uuid: $uuid)
}
"""


# ---------------------------------------------------------------------------
# Request / response Pydantic models.
# ---------------------------------------------------------------------------


class UpsertScheduledTaskFromArtifactRequest(BaseModel):
    """Request body for creating or updating a scheduled task artifact."""

    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    name: StrictStr
    instructions: StrictStr
    schedule_kind: Literal["ONCE", "RECURRING"]
    run_at: StrictStr | None = None
    schedule: StrictStr | None = None
    timezone: StrictStr | None = None
    active: StrictBool | None = None

    @field_validator("name", "instructions", "run_at", "schedule", "timezone")
    @classmethod
    def _reject_blank_or_padded_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return value
        if not value or not value.strip():
            raise ValueError(f"{info.field_name} cannot be blank")
        if value != value.strip():
            raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value

    @field_validator("run_at")
    @classmethod
    def _validate_run_at(cls, value: str | None) -> str | None:
        if value is None:
            return value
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
    def _require_schedule_fields(self) -> UpsertScheduledTaskFromArtifactRequest:
        if self.schedule_kind == "ONCE":
            if not self.run_at:
                raise ValueError("runAt is required")
        else:
            if not self.schedule:
                raise ValueError("schedule is required")
            if not self.timezone:
                raise ValueError("timezone is required")
        return self


class ToggleScheduledTaskActiveRequest(BaseModel):
    """Request body for toggling scheduled task active state."""

    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    active: StrictBool


class ScheduledTaskFromArtifactResponse(BaseModel):
    """Response for scheduled task artifact actions."""

    success: bool
    message: str | None = None
    error: str | None = None
    scheduled_task_uuid: str | None = None
    active: bool | None = None
    last_run_at: str | None = None
    next_run_at: str | None = None
    last_error: str | None = None


class ScheduledTaskBackendPayload(BaseModel):
    """Validated Syncly API payload for a scheduled-task mutation."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    uuid: StrictStr
    active: StrictBool
    last_run_at: StrictStr | None = Field(default=None, alias="lastRunAt")
    next_run_at: StrictStr | None = Field(default=None, alias="nextRunAt")
    last_error: StrictStr | None = Field(default=None, alias="lastError")
    schedule_kind: Literal["ONCE", "RECURRING"] | None = Field(default=None, alias="scheduleKind")
    backend_updated_at: StrictStr | None = Field(default=None, alias="updatedAt")

    @field_validator("uuid", "last_run_at", "next_run_at", "backend_updated_at")
    @classmethod
    def _reject_blank_or_padded_backend_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return value
        if not value:
            raise ValueError(f"{info.field_name} cannot be blank")
        if value != value.strip():
            raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


_DELETE_STATE_DELTA: dict[str, Any] = {
    "scheduled": False,
    "deleted": True,
    "saving": False,
    "saving_at": None,
    "save_failed_at": None,
    "active": False,
    "task_uuid": None,
    "last_run_at": None,
    "next_run_at": None,
    "last_error": None,
    "schedule_kind": None,
    "backend_updated_at": None,
}
_SAVING_STALE_SECONDS = 300


class ScheduledTaskSaveInProgressError(Exception):
    """Raised when another request already owns scheduled-task save for an artifact."""


def _save_claim_is_stale(state: dict[str, Any]) -> bool:
    saving_at = state.get("saving_at")
    if not saving_at:
        return True
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(str(saving_at))).total_seconds()
    except (TypeError, ValueError):
        return True
    return elapsed >= _SAVING_STALE_SECONDS


async def _mark_save_started(artifact_id: str) -> tuple[str, str | None]:
    for _attempt in range(2):
        artifact = await ArtifactService.get_artifact(artifact_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        current_state = _scheduled_task_state_from_artifact(artifact, artifact_id)
        if current_state.saving and not _save_claim_is_stale(current_state.to_delta()):
            raise ScheduledTaskSaveInProgressError

        claimed_at = datetime.now(timezone.utc).isoformat()
        _updated_artifact, _previous_state, updated = await ArtifactService.update_artifact_state_if_matches(
            artifact_id,
            {
                "saving": True,
                "saving_at": claimed_at,
                "save_failed_at": None,
            },
            {
                "task_uuid": current_state.task_uuid,
                "saving": current_state.saving,
                "saving_at": current_state.saving_at,
            },
        )
        if updated:
            return claimed_at, current_state.task_uuid
    raise ScheduledTaskSaveInProgressError


async def _mark_save_failed(artifact_id: str, claimed_at: str, task_uuid: str | None) -> None:
    try:
        await ArtifactService.update_artifact_state_if_matches(
            artifact_id,
            {
                "saving": False,
                "saving_at": None,
                "save_failed_at": datetime.now(timezone.utc).isoformat(),
            },
            {
                "task_uuid": task_uuid,
                "saving": True,
                "saving_at": claimed_at,
            },
        )
    except Exception:  # noqa: BLE001 - cleanup-only path must not replace the original backend failure.
        logger.warning(
            f"Failed to clear scheduled task save state for artifact_id={artifact_id}",
            exc_info=True,
        )


def _require_draft_scheduled_task_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != "draft_scheduled_task":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_scheduled_task artifact",
        )


def _scheduled_task_state_from_artifact(artifact: ArtifactData, artifact_id: str) -> DraftScheduledTaskState:
    try:
        return DraftScheduledTaskState.from_artifact(artifact)
    except ValidationError:
        detail = f"Artifact {artifact_id} has invalid scheduled task state"
        raise HTTPException(status_code=400, detail=detail) from None


def _artifact_task_uuid(artifact: ArtifactData, artifact_id: str) -> str | None:
    return _scheduled_task_state_from_artifact(artifact, artifact_id).task_uuid


def _reject_fresh_save_claim(state: DraftScheduledTaskState) -> None:
    if state.saving and not _save_claim_is_stale(state.to_delta()):
        raise HTTPException(status_code=409, detail="Scheduled task save is already in progress")


def _scheduled_task_backend_payload(raw_payload: Any) -> ScheduledTaskBackendPayload:
    if not isinstance(raw_payload, dict):
        raise InvalidBackendPayload("Scheduled task backend response must be an object")
    try:
        return ScheduledTaskBackendPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise InvalidBackendPayload("Scheduled task backend response is invalid") from exc


def _scheduled_task_state_update(task: ScheduledTaskBackendPayload) -> dict[str, Any]:
    return {
        "scheduled": True,
        "deleted": False,
        "saving": False,
        "saving_at": None,
        "save_failed_at": None,
        "task_uuid": task.uuid,
        "active": task.active,
        "last_run_at": task.last_run_at,
        "next_run_at": task.next_run_at,
        "last_error": task.last_error,
        "schedule_kind": task.schedule_kind,
        "backend_updated_at": task.backend_updated_at,
    }


def _validate_task_backend_match(
    *,
    task: ScheduledTaskBackendPayload,
    task_uuid: str,
    requested_active: bool | None = None,
) -> None:
    if task.uuid != task_uuid:
        raise InvalidBackendPayload("Backend returned a different scheduled task id")
    if requested_active is not None and task.active is not requested_active:
        raise InvalidBackendPayload("Backend returned a different active state")


def _scheduled_task_identity_expected_state(state: DraftScheduledTaskState, task_uuid: str | None) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "task_uuid": task_uuid,
        "saving": state.saving,
    }
    if state.saving:
        expected["saving_at"] = state.saving_at
    return expected


def _scheduled_task_toggle_expected_state(state: DraftScheduledTaskState, task_uuid: str) -> dict[str, Any]:
    expected = _scheduled_task_identity_expected_state(state, task_uuid)
    expected["active"] = state.active
    expected["backend_updated_at"] = state.backend_updated_at
    return expected


def _scheduled_task_response(
    *,
    success: bool,
    message: str | None = None,
    error: str | None = None,
    task: ScheduledTaskBackendPayload | None = None,
) -> ScheduledTaskFromArtifactResponse:
    if task is None:
        return ScheduledTaskFromArtifactResponse(success=success, message=message, error=error)
    return ScheduledTaskFromArtifactResponse(
        success=success,
        message=message,
        error=error,
        scheduled_task_uuid=task.uuid,
        active=task.active,
        last_run_at=task.last_run_at,
        next_run_at=task.next_run_at,
        last_error=task.last_error,
    )


def _backend_rejection_response(error: str) -> ScheduledTaskFromArtifactResponse:
    return _scheduled_task_response(success=False, error=error)


def _build_scheduled_task_input(
    *,
    artifact: ArtifactData,
    body: UpsertScheduledTaskFromArtifactRequest,
) -> dict[str, Any]:
    # Pydantic guarantees: name/instructions are exact non-empty strings;
    # schedule_kind ∈ {"ONCE", "RECURRING"}; the kind-specific fields
    # (run_at for ONCE, schedule + timezone for RECURRING) are present
    # and non-blank by the time we reach this builder.
    input_payload: dict[str, Any] = {
        "conversationId": artifact.conversation_id,
        "name": body.name,
        "instructions": body.instructions,
        "scheduleKind": body.schedule_kind,
    }

    existing_uuid = _artifact_task_uuid(artifact, artifact.id)
    if existing_uuid is not None:
        input_payload["uuid"] = existing_uuid
    if body.active is not None:
        input_payload["active"] = body.active

    if body.schedule_kind == "ONCE":
        input_payload["runAt"] = body.run_at
        if body.timezone:
            input_payload["timezone"] = body.timezone
        return input_payload

    input_payload["schedule"] = body.schedule
    input_payload["timezone"] = body.timezone
    return input_payload


# ---------------------------------------------------------------------------
# Public entry points — called from the three @router.post handlers in
# ``app/endpoints/artifacts.py``.
# ---------------------------------------------------------------------------


async def upsert_scheduled_task(
    *,
    artifact_id: str,
    body: UpsertScheduledTaskFromArtifactRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> ScheduledTaskFromArtifactResponse:
    """Create or update a scheduled task from a draft_scheduled_task artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    try:
        claimed_at, claimed_task_uuid = await _mark_save_started(artifact_id)
    except ScheduledTaskSaveInProgressError as exc:
        raise HTTPException(status_code=409, detail="Scheduled task save is already in progress") from exc

    artifact = await require_artifact(artifact_id)
    _require_draft_scheduled_task_artifact(artifact, artifact_id)
    input_payload = _build_scheduled_task_input(artifact=artifact, body=body)
    expected_task_uuid = input_payload.get("uuid")
    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        result = await execute_graphql(
            "UpsertAgentScheduledTask",
            UPSERT_AGENT_SCHEDULED_TASK_MUTATION,
            {"input": input_payload},
            tool_name="upsert_scheduled_task_from_artifact",
        )
    except ToolError as exc:
        await _mark_save_failed(artifact_id, claimed_at, claimed_task_uuid)
        return _backend_rejection_response(exc.message)
    except Exception:
        await _mark_save_failed(artifact_id, claimed_at, claimed_task_uuid)
        raise
    try:
        task = _scheduled_task_backend_payload(
            result.get("upsertAgentScheduledTask") if isinstance(result, dict) else None
        )
        if isinstance(expected_task_uuid, str):
            _validate_task_backend_match(task=task, task_uuid=expected_task_uuid)
        state_delta = _scheduled_task_state_update(task)
    except InvalidBackendPayload:
        await _mark_save_failed(artifact_id, claimed_at, claimed_task_uuid)
        return _scheduled_task_response(
            success=False,
            error="Scheduled task save failed: invalid backend response",
        )

    await _apply_state_delta_if_matches(
        artifact_id=artifact_id,
        delta=state_delta,
        expected_state={
            "task_uuid": claimed_task_uuid,
            "saving": True,
            "saving_at": claimed_at,
        },
        conflict_detail="Scheduled task save was superseded by a newer request",
    )
    return _scheduled_task_response(
        success=True,
        message="Scheduled task saved successfully",
        task=task,
    )


async def toggle_scheduled_task(
    *,
    artifact_id: str,
    body: ToggleScheduledTaskActiveRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> ScheduledTaskFromArtifactResponse:
    """Toggle scheduled task active state from a draft_scheduled_task artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    current_state = _scheduled_task_state_from_artifact(artifact, artifact_id)
    _reject_fresh_save_claim(current_state)
    task_uuid = current_state.task_uuid
    if task_uuid is None:
        raise HTTPException(
            status_code=400,
            detail="Artifact does not have a scheduled task to toggle",
        )

    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        result = await execute_graphql(
            "ToggleAgentScheduledTaskActive",
            TOGGLE_AGENT_SCHEDULED_TASK_ACTIVE_MUTATION,
            {"uuid": task_uuid, "active": body.active},
            tool_name="toggle_scheduled_task_from_artifact",
        )
    except ToolError as exc:
        return _backend_rejection_response(exc.message)
    try:
        task = _scheduled_task_backend_payload(
            result.get("toggleAgentScheduledTaskActive") if isinstance(result, dict) else None
        )
        _validate_task_backend_match(task=task, task_uuid=task_uuid, requested_active=body.active)
        state_delta = _scheduled_task_state_update(task)
    except InvalidBackendPayload:
        return _scheduled_task_response(
            success=False,
            error="Scheduled task toggle failed: invalid backend response",
        )

    await _apply_state_delta_if_matches(
        artifact_id=artifact_id,
        delta=state_delta,
        expected_state=_scheduled_task_toggle_expected_state(current_state, task_uuid),
        conflict_detail="Scheduled task changed while toggle was in progress",
        system_events=(
            backend_action_event(
                artifact=artifact,
                label=_SCHEDULED_TASK_LABEL,
                action_name="resume" if body.active else "pause",
                summary={
                    "task_uuid": task_uuid,
                    "action": "resume" if body.active else "pause",
                    "active": body.active,
                },
            ),
        ),
    )
    return _scheduled_task_response(
        success=True,
        message="Scheduled task updated successfully",
        task=task,
    )


async def delete_scheduled_task(
    *,
    artifact_id: str,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> ScheduledTaskFromArtifactResponse:
    """Delete a scheduled task from a draft_scheduled_task artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    current_state = _scheduled_task_state_from_artifact(artifact, artifact_id)
    _reject_fresh_save_claim(current_state)
    task_uuid = current_state.task_uuid
    if task_uuid is None:
        await _apply_state_delta_if_matches(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            expected_state=_scheduled_task_identity_expected_state(current_state, None),
            conflict_detail="Scheduled task changed while delete was in progress",
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task already deleted",
        )

    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    try:
        result = await execute_graphql(
            "DeleteAgentScheduledTask",
            DELETE_AGENT_SCHEDULED_TASK_MUTATION,
            {"uuid": task_uuid},
            tool_name="delete_scheduled_task_from_artifact",
        )
    except ToolError as exc:
        return _backend_rejection_response(exc.message)
    if not isinstance(result, dict) or result.get("deleteAgentScheduledTask") is not True:
        return _scheduled_task_response(
            success=False,
            error="Scheduled task delete failed: invalid backend response",
        )

    await _apply_state_delta_if_matches(
        artifact_id=artifact_id,
        delta=dict(_DELETE_STATE_DELTA),
        expected_state=_scheduled_task_identity_expected_state(current_state, task_uuid),
        conflict_detail="Scheduled task changed while delete was in progress",
    )
    return _scheduled_task_response(
        success=True,
        message="Scheduled task deleted successfully",
    )


__all__ = [
    "ScheduledTaskFromArtifactResponse",
    "ToggleScheduledTaskActiveRequest",
    "UpsertScheduledTaskFromArtifactRequest",
    "delete_scheduled_task",
    "toggle_scheduled_task",
    "upsert_scheduled_task",
]
