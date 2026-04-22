"""
Artifact Endpoints for managing interactive UI component artifacts.
"""

import asyncio
from datetime import datetime, timezone
import json
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from framework.artifacts import get_artifact as _lookup_artifact, list_artifacts as _list_artifacts
from framework.artifacts.context_writer import write_artifact_action_part
from framework.artifacts.summarizers import get_summarizer
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ArtifactService
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()


async def _write_action_context_if_transitioned(
    artifact: ArtifactData,
    old_state: dict[str, Any],
    new_state: dict[str, Any],
) -> None:
    """Write system_context parts for any artifact actions that just transitioned.

    Compares old_state vs new_state; only writes when a spec-defined action
    field transitions from falsy to truthy (first occurrence).
    """
    db = await get_database()
    spec = await _lookup_artifact(db, artifact.artifact_type)
    if not spec or not spec.actions:
        return
    summarizer = get_summarizer(spec.summarizer_name)
    for action_name, timestamp_key in spec.actions.items():
        if new_state.get(action_name) and not old_state.get(action_name):
            try:
                content_dict = artifact.content if isinstance(artifact.content, dict) else {}
                summary_dict = summarizer(content_dict, artifact.artifact_type)
                timestamp = new_state.get(timestamp_key) if timestamp_key else None
                if summary_dict and isinstance(summary_dict, dict):
                    summary_dict["action"] = action_name
                    if timestamp:
                        summary_dict["at"] = str(timestamp)
                summary = json.dumps(summary_dict, ensure_ascii=False, default=str) if summary_dict else spec.label
                await write_artifact_action_part(
                    conversation_id=artifact.conversation_id,
                    artifact_id=artifact.artifact_id,
                    artifact_type=artifact.artifact_type,
                    label=spec.label,
                    action_name=action_name,
                    timestamp=str(timestamp) if timestamp else None,
                    summary=summary,
                )
            except (RuntimeError, OSError) as e:
                logger.warning(
                    "Failed to write action context for %s:%s action=%s: %s",
                    artifact.artifact_type,
                    artifact.artifact_id,
                    action_name,
                    e,
                )


router = APIRouter(prefix="/artifacts", tags=["artifacts"])
_CREATE_TASK_LOCKS: dict[str, asyncio.Lock] = {}
_CREATE_TASK_LOCKS_GUARD = asyncio.Lock()
_CREATING_STALE_SECONDS = 300


def _is_internal_artifact(artifact: ArtifactData) -> bool:
    return ArtifactService.is_internal_artifact_type(artifact.artifact_type)


# GraphQL mutation for creating meetings
CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION = """
mutation CreateMeetingInGoogleCalendar($input: CreateMeetingInGoogleCalendarInput!) {
  createMeetingInGoogleCalendar(input: $input) {
    success
    eventId
    meeting {
      uuid
      name
      meetingLink
      timezone
      startDateTime
      endDateTime
      isRecurring
      hasBotScheduled
      source
      sourceRecordId
      __typename
    }
    errors
  }
}
"""

CREATE_TASK_MUTATION = """
mutation NewTask($input: NewTaskInput!) {
  newTask(input: $input) {
    task {
      uuid
      name
      dueAt
      __typename
    }
    __typename
  }
}
"""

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


class ArtifactStateUpdate(BaseModel):
    """Request body for updating artifact state."""

    state: dict[str, Any]


class ArtifactContentUpdate(BaseModel):
    """Request body for updating artifact content."""

    content: dict[str, Any]


class ScheduleMeetingRequest(BaseModel):
    """Request body for scheduling a meeting from a draft_meeting_invite artifact."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: str
    start_date_time: str
    end_date_time: str
    timezone: str | None = None
    description: str | None = None
    attendee_emails: list[str] | None = None


class ScheduleMeetingResponse(BaseModel):
    """Response for scheduling a meeting."""

    success: bool
    message: str | None = None
    error: str | None = None
    meeting_uuid: str | None = None
    meeting_link: str | None = None


class TaskAssigneeInput(BaseModel):
    """Task assignee payload."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    user_id: str
    email: str | None = None


class TaskRecordInput(BaseModel):
    """Related CRM record for a task."""

    id: str
    name: str | None = None
    type: str | None = None


class CreateTaskFromArtifactRequest(BaseModel):
    """Request body for creating a task from a draft_task artifact."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: str
    description: str | None = None
    due_at: str | None = None
    assignees: list[TaskAssigneeInput] | None = None
    record: TaskRecordInput | None = None


class CreateTaskFromArtifactResponse(BaseModel):
    """Response for creating a task from artifact content."""

    success: bool
    message: str | None = None
    error: str | None = None
    task_uuid: str | None = None


class UpsertScheduledTaskFromArtifactRequest(BaseModel):
    """Request body for creating or updating a scheduled task artifact."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: str
    instructions: str
    schedule_kind: str
    run_at: str | None = None
    schedule: str | None = None
    timezone: str | None = None
    active: bool | None = None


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


class ArtifactResponse(BaseModel):
    """Response model for artifact data."""

    artifact_id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any]
    state: dict[str, Any]
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


def _artifact_to_response(artifact: ArtifactData) -> ArtifactResponse:
    """Convert ArtifactData to API response."""
    return ArtifactResponse(
        artifact_id=artifact.artifact_id,
        conversation_id=artifact.conversation_id,
        artifact_type=artifact.artifact_type,
        content=artifact.content,
        state=artifact.state,
        created_by_part_id=artifact.created_by_part_id,
        updated_by_part_id=artifact.updated_by_part_id,
        created_at=artifact.created_at.isoformat() if artifact.created_at else None,
        updated_at=artifact.updated_at.isoformat() if artifact.updated_at else None,
    )


def _normalize_task_record_type(record_type: str | None) -> str | None:
    if record_type is None:
        return None
    normalized = record_type.strip()
    if not normalized:
        return None

    mapped = {
        "account": "Account",
        "accounts": "Account",
        "opportunity": "Opportunity",
        "opportunities": "Opportunity",
        "contact": "Contact",
        "contacts": "Contact",
        "lead": "Lead",
        "leads": "Lead",
    }
    return mapped.get(normalized.lower(), normalized)


async def _get_create_task_lock(artifact_id: str) -> asyncio.Lock:
    """Get (or create) a process-local lock for task creation per artifact."""
    async with _CREATE_TASK_LOCKS_GUARD:
        existing_lock = _CREATE_TASK_LOCKS.get(artifact_id)
        if existing_lock is not None:
            return existing_lock
        created_lock = asyncio.Lock()
        _CREATE_TASK_LOCKS[artifact_id] = created_lock
        return created_lock


def _require_draft_scheduled_task_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != "draft_scheduled_task":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_scheduled_task artifact",
        )


def _normalize_required_text(value: str, field_name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise HTTPException(status_code=400, detail=f"{field_name} is required")
    return normalized


def _normalize_schedule_kind(value: str) -> str:
    normalized = value.strip().upper()
    if normalized not in {"ONCE", "RECURRING"}:
        raise HTTPException(
            status_code=400,
            detail="scheduleKind must be ONCE or RECURRING",
        )
    return normalized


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
    input_payload: dict[str, Any] = {
        "conversationId": artifact.conversation_id,
        "name": _normalize_required_text(body.name, "name"),
        "instructions": _normalize_required_text(body.instructions, "instructions"),
        "scheduleKind": _normalize_schedule_kind(body.schedule_kind),
    }

    existing_uuid = _artifact_scheduled_task_uuid(artifact)
    if existing_uuid is not None:
        input_payload["uuid"] = existing_uuid
    if body.active is not None:
        input_payload["active"] = body.active

    if input_payload["scheduleKind"] == "ONCE":
        if body.run_at is None or not body.run_at.strip():
            raise HTTPException(status_code=400, detail="runAt is required")
        input_payload["runAt"] = body.run_at.strip()
        if body.timezone and body.timezone.strip():
            input_payload["timezone"] = body.timezone.strip()
        return input_payload

    if body.schedule is None or not body.schedule.strip():
        raise HTTPException(status_code=400, detail="schedule is required")
    if body.timezone is None or not body.timezone.strip():
        raise HTTPException(status_code=400, detail="timezone is required")
    input_payload["schedule"] = body.schedule.strip()
    input_payload["timezone"] = body.timezone.strip()
    return input_payload


@router.get("/types")
async def list_artifact_types() -> list[dict]:
    """Return artifact type specs for frontend rendering config."""
    db = await get_database()
    return [
        {
            "id": spec.id,
            "name": spec.name,
            "label": spec.label,
            "inlineTitle": spec.inline_title,
            "icon": spec.icon,
            "streamingStatus": spec.streaming_status,
            "defaultStatus": spec.default_status,
            "displayMode": spec.display_mode,
        }
        for spec in await _list_artifacts(db=db)
    ]


@router.get("/{artifact_id}", response_model=ArtifactResponse)
async def get_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Get an artifact by ID.

    Returns the artifact data including content and current state.
    """
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    if _is_internal_artifact(artifact):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )

    return _artifact_to_response(artifact)


@router.patch("/{artifact_id}/state", response_model=ArtifactResponse)
async def update_artifact_state(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactStateUpdate = Body(...),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Update an artifact's state.

    This endpoint is called when users interact with artifacts (e.g., clicking "Send"
    on an email draft, confirming a meeting, etc.). The state is merged with existing state.

    Example state updates:
    - Email sent: {"sent": true, "sent_at": "2026-01-24T10:30:00Z"}
    - Meeting confirmed: {"confirmed": true, "confirmed_at": "2026-01-24T10:30:00Z",
      "selected_time": "2026-01-25T10:00:00Z"}
    - Cancelled: {"cancelled": true, "cancelled_at": "2026-01-24T10:30:00Z"}
    """
    artifact, previous_state = await ArtifactService.update_artifact_state_for_user_with_previous(
        artifact_id=artifact_id,
        state=body.state,
        user_id=current_user.auth0_user_id,
    )

    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await _write_action_context_if_transitioned(artifact, previous_state, artifact.state)

    return _artifact_to_response(artifact)


@router.patch("/{artifact_id}/content", response_model=ArtifactResponse)
async def update_artifact_content(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactContentUpdate = Body(...),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Replace an artifact's content.

    This endpoint supports inline editing for artifact-backed UI components.
    """
    updated = await ArtifactService.update_artifact_content_for_user(
        artifact_id=artifact_id,
        content=body.content,
        updated_by_part_id=current_user.auth0_user_id,
        user_id=current_user.auth0_user_id,
    )
    if not updated:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    try:
        from framework.artifacts.context_writer import write_artifact_context

        content_dict = updated.content if isinstance(updated.content, dict) else {}
        state_dict = updated.state if isinstance(updated.state, dict) else {}
        await write_artifact_context(
            conversation_id=updated.conversation_id,
            artifact_id=artifact_id,
            artifact_type=updated.artifact_type,
            content=content_dict,
            state=state_dict,
        )
    except (RuntimeError, OSError) as e:
        logger.warning(f"Failed to write content-update context for {artifact_id}: {e}")

    return _artifact_to_response(updated)


@router.get("/{artifact_id}/download")
async def download_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    output_format: str = Query("docx", alias="format", description="Export format (currently: docx)"),
    current_user: Auth0User = Depends(get_current_user),
) -> Response:
    """Download a report artifact as DOCX.

    Converts the report's Markdown content to the requested format.
    Currently supports DOCX.
    """
    if output_format != "docx":
        raise HTTPException(status_code=400, detail=f"Unsupported format: {output_format}. Supported: docx")

    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    if artifact.artifact_type != "report":
        raise HTTPException(status_code=400, detail="Download is only supported for report artifacts")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )

    content = artifact.content if isinstance(artifact.content, dict) else {}
    markdown = content.get("content", "")
    title = content.get("title", "Report")

    if not markdown:
        raise HTTPException(status_code=400, detail="Report has no content")

    try:
        from framework.services.docx_export import markdown_to_docx

        docx_bytes = markdown_to_docx(markdown, title=title)
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to convert report {artifact_id} to DOCX: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to convert report to DOCX") from e

    safe_filename = "".join(c if c.isalnum() or c in " -_" else "_" for c in title).strip() or "Report"
    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}.docx"'},
    )


@router.get("/conversation/{conversation_id}", response_model=list[ArtifactResponse])
async def get_conversation_artifacts(
    conversation_id: str = Path(..., description="Conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> list[ArtifactResponse]:
    """Get all artifacts for a conversation.

    Returns artifacts ordered by creation time.
    """
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
    )
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    artifacts = [artifact for artifact in artifacts if not _is_internal_artifact(artifact)]

    return [_artifact_to_response(a) for a in artifacts]


@router.post("/{artifact_id}/create-task", response_model=CreateTaskFromArtifactResponse)
async def create_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: CreateTaskFromArtifactRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> CreateTaskFromArtifactResponse:
    """Create a task from a draft_task artifact and persist creation state."""
    artifact_for_authz = await ArtifactService.get_artifact(artifact_id)
    if not artifact_for_authz:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact_for_authz.conversation_id,
        current_user.auth0_user_id,
    )

    if artifact_for_authz.artifact_type != "draft_task":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_task artifact",
        )

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Task name is required")

    creation_lock = await _get_create_task_lock(artifact_id)
    try:
        async with creation_lock:
            artifact = await ArtifactService.get_artifact(artifact_id)
            if not artifact:
                raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

            artifact_state = artifact.state if isinstance(artifact.state, dict) else {}
            if artifact_state.get("created"):
                return CreateTaskFromArtifactResponse(
                    success=False,
                    error="Task has already been created from this draft",
                    task_uuid=artifact_state.get("task_uuid"),
                )
            if artifact_state.get("creating"):
                creating_at = artifact_state.get("creating_at")
                is_stale = True
                if creating_at:
                    try:
                        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(creating_at)).total_seconds()
                        is_stale = elapsed >= _CREATING_STALE_SECONDS
                    except (ValueError, TypeError):
                        pass
                if not is_stale:
                    return CreateTaskFromArtifactResponse(
                        success=False,
                        error="Task creation is already in progress for this draft",
                        task_uuid=artifact_state.get("task_uuid"),
                    )
                logger.warning(
                    "Stale creating state for artifact_id=%s (creating_at=%s), allowing re-creation",
                    artifact_id,
                    creating_at,
                )

            now_iso = datetime.now(timezone.utc).isoformat()
            creating_state = await ArtifactService.update_artifact_state(
                artifact_id,
                {
                    "creating": True,
                    "creating_at": now_iso,
                },
            )
            if creating_state is None:
                raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

            async def _clear_creating_flag() -> None:
                try:
                    await ArtifactService.update_artifact_state(
                        artifact_id,
                        {
                            "creating": False,
                            "create_failed_at": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                except (RuntimeError, OSError):
                    logger.warning(
                        "Failed to clear creating state for artifact_id=%s",
                        artifact_id,
                        exc_info=True,
                    )

            created_task_uuid: str | None = None
            try:
                _set_request_tool_context(
                    current_user=current_user,
                    credentials=credentials,
                )

                input_payload: dict[str, Any] = {
                    "name": name,
                    "source": "syncly",
                    "order": 0,
                }
                if body.description and body.description.strip():
                    input_payload["description"] = body.description.strip()
                if body.due_at and body.due_at.strip():
                    input_payload["dueAt"] = body.due_at.strip()
                if body.assignees:
                    assignees_payload: list[str] = []
                    for assignee in body.assignees:
                        assignee_user_id = assignee.user_id.strip()
                        if not assignee_user_id:
                            raise HTTPException(status_code=400, detail="Assignee userId is required")
                        assignees_payload.append(assignee_user_id)
                    if assignees_payload:
                        input_payload["assignees"] = assignees_payload
                if body.record:
                    record_id = body.record.id.strip()
                    if not record_id:
                        raise HTTPException(status_code=400, detail="Task record id is required")
                    input_payload["recordUuid"] = record_id
                    record_type = _normalize_task_record_type(body.record.type)
                    if record_type is not None:
                        input_payload["recordType"] = record_type

                result = await execute_graphql(
                    "NewTask",
                    CREATE_TASK_MUTATION,
                    {"input": input_payload},
                    tool_name="create_task_from_artifact",
                )
                new_task_payload = result.get("newTask", {}) if isinstance(result, dict) else {}
                task = new_task_payload.get("task") if isinstance(new_task_payload, dict) else None
                if not isinstance(task, dict):
                    await _clear_creating_flag()
                    return CreateTaskFromArtifactResponse(
                        success=False, error="Task creation failed: invalid backend response"
                    )

                task_uuid = task.get("uuid")
                if not isinstance(task_uuid, str) or not task_uuid.strip():
                    await _clear_creating_flag()
                    return CreateTaskFromArtifactResponse(
                        success=False, error="Task creation failed: missing task UUID"
                    )
                created_task_uuid = task_uuid.strip()

                new_task_state = {
                    "created": True,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "task_uuid": created_task_uuid,
                    "creating": False,
                }
                created_state, previous_state = await ArtifactService.update_artifact_state_with_previous(
                    artifact_id,
                    new_task_state,
                )
                if created_state is None:
                    raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

                await _write_action_context_if_transitioned(
                    created_state,
                    previous_state,
                    created_state.state,
                )

                return CreateTaskFromArtifactResponse(
                    success=True,
                    message="Task created successfully",
                    task_uuid=created_task_uuid,
                )
            except HTTPException:
                if created_task_uuid is None:
                    await _clear_creating_flag()
                raise
            except Exception:
                if created_task_uuid is None:
                    await _clear_creating_flag()
                logger.error(
                    "Failed to create task from artifact artifact_id=%s user_id=%s",
                    artifact_id,
                    current_user.auth0_user_id,
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail="Failed to create task from artifact") from None
    finally:
        # Cleanup stale lock entries after all code paths; only remove if this
        # exact lock is currently stored and not held by another waiter/owner.
        async with _CREATE_TASK_LOCKS_GUARD:
            current = _CREATE_TASK_LOCKS.get(artifact_id)
            if current is creation_lock and not creation_lock.locked():
                _CREATE_TASK_LOCKS.pop(artifact_id, None)


@router.post(
    "/{artifact_id}/scheduled-task",
    response_model=ScheduledTaskFromArtifactResponse,
)
async def upsert_scheduled_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: UpsertScheduledTaskFromArtifactRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ScheduledTaskFromArtifactResponse:
    """Create or update a scheduled task from a draft_scheduled_task artifact."""
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    try:
        _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

        input_payload = _build_scheduled_task_input(
            artifact=artifact,
            body=body,
        )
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

        scheduled_delta = _scheduled_task_state_update(task)
        updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
            artifact_id,
            scheduled_delta,
        )
        if updated_artifact is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        await _write_action_context_if_transitioned(
            updated_artifact,
            previous_state,
            updated_artifact.state,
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
            "Failed to upsert scheduled task from artifact artifact_id=%s user_id=%s",
            artifact_id,
            current_user.auth0_user_id,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to save scheduled task") from None


@router.post(
    "/{artifact_id}/scheduled-task/active",
    response_model=ScheduledTaskFromArtifactResponse,
)
async def toggle_scheduled_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ToggleScheduledTaskActiveRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ScheduledTaskFromArtifactResponse:
    """Toggle scheduled task active state from a draft_scheduled_task artifact."""
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    scheduled_task_uuid = _artifact_scheduled_task_uuid(artifact)
    if scheduled_task_uuid is None:
        raise HTTPException(
            status_code=400,
            detail="Artifact does not have a scheduled task to toggle",
        )

    try:
        _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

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

        toggle_delta = _scheduled_task_state_update(task)
        updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
            artifact_id,
            toggle_delta,
        )
        if updated_artifact is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        await _write_action_context_if_transitioned(
            updated_artifact,
            previous_state,
            updated_artifact.state,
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
            "Failed to toggle scheduled task from artifact artifact_id=%s user_id=%s",
            artifact_id,
            current_user.auth0_user_id,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to toggle scheduled task") from None


@router.delete(
    "/{artifact_id}/scheduled-task",
    response_model=ScheduledTaskFromArtifactResponse,
)
async def delete_scheduled_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ScheduledTaskFromArtifactResponse:
    """Delete a scheduled task from a draft_scheduled_task artifact."""
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )
    _require_draft_scheduled_task_artifact(artifact, artifact_id)

    scheduled_task_uuid = _artifact_scheduled_task_uuid(artifact)
    if scheduled_task_uuid is None:
        delete_delta: dict[str, Any] = {
            "scheduled": False,
            "deleted": True,
            "active": False,
            "scheduled_task_uuid": None,
            "last_run_at": None,
            "next_run_at": None,
            "last_error": None,
        }
        updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
            artifact_id,
            delete_delta,
        )
        if updated_artifact is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        await _write_action_context_if_transitioned(
            updated_artifact,
            previous_state,
            updated_artifact.state,
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task already deleted",
        )

    try:
        _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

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

        delete_delta_confirmed: dict[str, Any] = {
            "scheduled": False,
            "deleted": True,
            "active": False,
            "scheduled_task_uuid": None,
            "last_run_at": None,
            "next_run_at": None,
            "last_error": None,
        }
        updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
            artifact_id,
            delete_delta_confirmed,
        )
        if updated_artifact is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        await _write_action_context_if_transitioned(
            updated_artifact,
            previous_state,
            updated_artifact.state,
        )
        return _scheduled_task_response(
            success=True,
            message="Scheduled task deleted successfully",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Failed to delete scheduled task from artifact artifact_id=%s user_id=%s",
            artifact_id,
            current_user.auth0_user_id,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to delete scheduled task") from None


class ArtifactInteractionRequest(BaseModel):
    """Request body for recording a user interaction with an artifact."""

    action: str
    data: dict[str, Any] = {}


@router.post("/{artifact_id}/interaction")
async def record_artifact_interaction(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactInteractionRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
) -> dict:
    """Record a user interaction with an artifact.

    Writes a system_context part so the model sees user actions
    (e.g. clicking a meeting in a calendar, selecting a time slot).
    """
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    if _is_internal_artifact(artifact):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )

    db = await get_database()
    spec = await _lookup_artifact(db, artifact.artifact_type)
    await write_artifact_action_part(
        conversation_id=artifact.conversation_id,
        artifact_id=artifact_id,
        artifact_type=artifact.artifact_type,
        label=spec.label if spec else artifact.artifact_type,
        action_name=body.action,
        timestamp=None,
        summary=json.dumps(body.data, ensure_ascii=False, default=str),
    )
    return {"ok": True}


@router.post("/{artifact_id}/schedule-meeting", response_model=ScheduleMeetingResponse)
async def schedule_meeting_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ScheduleMeetingRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ScheduleMeetingResponse:
    """Schedule a meeting from a draft_meeting_invite artifact.

    Creates the meeting in Google Calendar via GraphQL and updates the artifact state.
    """
    # Get the artifact
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
    )

    if artifact.artifact_type != "draft_meeting_invite":
        raise HTTPException(status_code=400, detail=f"Artifact {artifact_id} is not a draft_meeting_invite artifact")

    # Check if already scheduled
    artifact_state = artifact.state if isinstance(artifact.state, dict) else {}
    if artifact_state.get("scheduled"):
        return ScheduleMeetingResponse(
            success=False,
            error="Meeting has already been scheduled",
            meeting_uuid=artifact_state.get("meeting_uuid"),
            meeting_link=artifact_state.get("meeting_link"),
        )

    try:
        _set_request_tool_context(
            current_user=current_user,
            credentials=credentials,
        )

        # Build the GraphQL input
        meeting_payload: dict[str, Any] = {
            "name": body.name,
            "startDateTime": body.start_date_time,
            "endDateTime": body.end_date_time,
        }
        if body.timezone:
            meeting_payload["timezone"] = body.timezone
        if body.description:
            meeting_payload["description"] = body.description

        input_payload: dict[str, Any] = {
            "createMeetLink": True,
            "overwriteExisting": False,
            "meeting": meeting_payload,
        }
        if body.attendee_emails:
            input_payload["attendeeEmails"] = body.attendee_emails

        # Execute the GraphQL mutation
        result = await execute_graphql(
            "CreateMeetingInGoogleCalendar",
            CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
            {"input": input_payload},
            tool_name="schedule_meeting_from_artifact",
        )

        mutation_result = result.get("createMeetingInGoogleCalendar", {})
        if not isinstance(mutation_result, dict):
            raise HTTPException(
                status_code=502,
                detail="Invalid response from meeting scheduler",
            )

        if mutation_result.get("success"):
            meeting = mutation_result.get("meeting", {})
            meeting_uuid = meeting.get("uuid")
            meeting_link = meeting.get("meetingLink")

            new_meeting_state = {
                "scheduled": True,
                "scheduled_at": datetime.now(timezone.utc).isoformat(),
                "meeting_uuid": meeting_uuid,
                "meeting_link": meeting_link,
            }
            updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
                artifact_id,
                new_meeting_state,
            )
            if updated_artifact is None:
                raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
            await _write_action_context_if_transitioned(
                updated_artifact,
                previous_state,
                updated_artifact.state,
            )

            return ScheduleMeetingResponse(
                success=True,
                message="Meeting scheduled successfully",
                meeting_uuid=meeting_uuid,
                meeting_link=meeting_link,
            )
        else:
            errors = mutation_result.get("errors", [])
            error_msg = "; ".join(errors) if errors else "Failed to create meeting"
            return ScheduleMeetingResponse(
                success=False,
                error=error_msg,
            )

    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Failed to schedule meeting from artifact artifact_id=%s user_id=%s",
            artifact_id,
            current_user.auth0_user_id,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to schedule meeting from artifact") from None
