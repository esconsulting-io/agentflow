"""Scheduled-task artifact endpoint helpers.

Holds the mutation constants, request/response models, and control flow for
the upsert / toggle / delete endpoints that act on ``draft_scheduled_task``
artifacts. ``app/endpoints/artifacts.py`` keeps the ``@router.post``
signatures (so FastAPI's dependency injection remains on the surface) and
delegates each body to the ``upsert_scheduled_task`` / ``toggle_scheduled_task``
/ ``delete_scheduled_task`` coroutines here.

The ``require_artifact`` and ``write_action_context`` callbacks are injected
from artifacts.py to avoid a circular import — those helpers have other
callers in artifacts.py that don't want a second source of truth.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator, model_validator
from pydantic.alias_generators import to_camel

from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.database.base import ArtifactData
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ArtifactService
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()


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


_NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class UpsertScheduledTaskFromArtifactRequest(BaseModel):
    """Request body for creating or updating a scheduled task artifact."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: _NonBlankStr
    instructions: _NonBlankStr
    schedule_kind: Literal["ONCE", "RECURRING"]
    run_at: str | None = None
    schedule: str | None = None
    timezone: str | None = None
    active: bool | None = None

    @field_validator("schedule_kind", mode="before")
    @classmethod
    def _upper_schedule_kind(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("run_at", "schedule", "timezone", mode="before")
    @classmethod
    def _strip_optional(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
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

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    active: bool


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


# ---------------------------------------------------------------------------
# Helpers.
# ---------------------------------------------------------------------------


_DELETE_STATE_DELTA: dict[str, Any] = {
    "scheduled": False,
    "deleted": True,
    "active": False,
    "scheduled_task_uuid": None,
    "last_run_at": None,
    "next_run_at": None,
    "last_error": None,
}


RequireArtifact = Callable[[str], Awaitable[ArtifactData]]
WriteActionContext = Callable[[ArtifactData, dict[str, Any], dict[str, Any]], Awaitable[None]]


def _require_draft_scheduled_task_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != "draft_scheduled_task":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_scheduled_task artifact",
        )


def _artifact_scheduled_task_uuid(artifact: ArtifactData) -> str | None:
    state = artifact.state if isinstance(artifact.state, dict) else {}
    value = state.get("scheduled_task_uuid")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _scheduled_task_state_update(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "scheduled": True,
        "deleted": False,
        "scheduled_task_uuid": task.get("uuid"),
        "active": bool(task.get("active")),
        "last_run_at": task.get("lastRunAt"),
        "next_run_at": task.get("nextRunAt"),
        "last_error": task.get("lastError"),
        "schedule_kind": task.get("scheduleKind"),
        "scheduled_task_updated_at": task.get("updatedAt"),
    }


def _scheduled_task_response(
    *,
    success: bool,
    message: str | None = None,
    error: str | None = None,
    task: dict[str, Any] | None = None,
) -> ScheduledTaskFromArtifactResponse:
    return ScheduledTaskFromArtifactResponse(
        success=success,
        message=message,
        error=error,
        scheduled_task_uuid=str(task.get("uuid")) if isinstance(task, dict) and task.get("uuid") else None,
        active=bool(task.get("active")) if isinstance(task, dict) and task.get("active") is not None else None,
        last_run_at=str(task.get("lastRunAt"))
        if isinstance(task, dict) and task.get("lastRunAt") is not None
        else None,
        next_run_at=str(task.get("nextRunAt"))
        if isinstance(task, dict) and task.get("nextRunAt") is not None
        else None,
        last_error=str(task.get("lastError")) if isinstance(task, dict) and task.get("lastError") is not None else None,
    )


def _build_scheduled_task_input(
    *,
    artifact: ArtifactData,
    body: UpsertScheduledTaskFromArtifactRequest,
) -> dict[str, Any]:
    # Pydantic guarantees: name/instructions are stripped + non-empty;
    # schedule_kind ∈ {"ONCE", "RECURRING"}; the kind-specific fields
    # (run_at for ONCE, schedule + timezone for RECURRING) are present
    # and non-blank by the time we reach this builder.
    input_payload: dict[str, Any] = {
        "conversationId": artifact.conversation_id,
        "name": body.name,
        "instructions": body.instructions,
        "scheduleKind": body.schedule_kind,
    }

    existing_uuid = _artifact_scheduled_task_uuid(artifact)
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


async def _apply_state_delta(
    *,
    artifact_id: str,
    delta: dict[str, Any],
    write_action_context: WriteActionContext,
) -> None:
    updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
        artifact_id,
        delta,
    )
    if updated_artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    await write_action_context(updated_artifact, previous_state, updated_artifact.state)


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
    write_action_context: WriteActionContext,
) -> ScheduledTaskFromArtifactResponse:
    """Create or update a scheduled task from a draft_scheduled_task artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        input_payload = _build_scheduled_task_input(artifact=artifact, body=body)
        result = await execute_graphql(
            "UpsertAgentScheduledTask",
            UPSERT_AGENT_SCHEDULED_TASK_MUTATION,
            {"input": input_payload},
            tool_name="upsert_scheduled_task_from_artifact",
        )
        task = result.get("upsertAgentScheduledTask") if isinstance(result, dict) else None
        if not isinstance(task, dict):
            return _scheduled_task_response(
                success=False,
                error="Scheduled task save failed: invalid backend response",
            )

        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=_scheduled_task_state_update(task),
            write_action_context=write_action_context,
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task saved successfully",
            task=task,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error(
            f"Failed to upsert scheduled task from artifact artifact_id={artifact_id} "
            f"user_id={current_user.auth0_user_id}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to save scheduled task") from None


async def toggle_scheduled_task(
    *,
    artifact_id: str,
    body: ToggleScheduledTaskActiveRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
    write_action_context: WriteActionContext,
) -> ScheduledTaskFromArtifactResponse:
    """Toggle scheduled task active state from a draft_scheduled_task artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    scheduled_task_uuid = _artifact_scheduled_task_uuid(artifact)
    if scheduled_task_uuid is None:
        raise HTTPException(
            status_code=400,
            detail="Artifact does not have a scheduled task to toggle",
        )

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        result = await execute_graphql(
            "ToggleAgentScheduledTaskActive",
            TOGGLE_AGENT_SCHEDULED_TASK_ACTIVE_MUTATION,
            {"uuid": scheduled_task_uuid, "active": body.active},
            tool_name="toggle_scheduled_task_from_artifact",
        )
        task = result.get("toggleAgentScheduledTaskActive") if isinstance(result, dict) else None
        if not isinstance(task, dict):
            return _scheduled_task_response(
                success=False,
                error="Scheduled task toggle failed: invalid backend response",
            )

        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=_scheduled_task_state_update(task),
            write_action_context=write_action_context,
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task updated successfully",
            task=task,
        )
    except HTTPException:
        raise
    except Exception:
        logger.error(
            f"Failed to toggle scheduled task from artifact artifact_id={artifact_id} "
            f"user_id={current_user.auth0_user_id}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to toggle scheduled task") from None


async def delete_scheduled_task(
    *,
    artifact_id: str,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
    write_action_context: WriteActionContext,
) -> ScheduledTaskFromArtifactResponse:
    """Delete a scheduled task from a draft_scheduled_task artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    scheduled_task_uuid = _artifact_scheduled_task_uuid(artifact)
    if scheduled_task_uuid is None:
        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            write_action_context=write_action_context,
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task already deleted",
        )

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        result = await execute_graphql(
            "DeleteAgentScheduledTask",
            DELETE_AGENT_SCHEDULED_TASK_MUTATION,
            {"uuid": scheduled_task_uuid},
            tool_name="delete_scheduled_task_from_artifact",
        )
        if not isinstance(result, dict) or result.get("deleteAgentScheduledTask") is not True:
            return _scheduled_task_response(
                success=False,
                error="Scheduled task delete failed: invalid backend response",
            )

        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            write_action_context=write_action_context,
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task deleted successfully",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error(
            f"Failed to delete scheduled task from artifact artifact_id={artifact_id} "
            f"user_id={current_user.auth0_user_id}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to delete scheduled task") from None


__all__ = [
    "ScheduledTaskFromArtifactResponse",
    "ToggleScheduledTaskActiveRequest",
    "UpsertScheduledTaskFromArtifactRequest",
    "delete_scheduled_task",
    "toggle_scheduled_task",
    "upsert_scheduled_task",
]
