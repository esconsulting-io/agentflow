"""
Artifact Endpoints for managing interactive UI component artifacts.
"""

import asyncio
from datetime import datetime, timezone
import json
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic.alias_generators import to_camel

from app.endpoints.artifact_action_routes import register_artifact_action_routes
from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from app.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.artifacts import get_artifact as _lookup_artifact, list_artifacts as _list_artifacts
from framework.artifacts.action_metadata import resolve_artifact_action_surface
from framework.artifacts.context_writer import write_artifact_action_part
from framework.artifacts.defaults import get_artifact_runtime_config
from framework.artifacts.follow_up import artifact_action_follow_up_part_id, trigger_artifact_action_follow_up
from framework.artifacts.preview import compute_artifact_preview
from framework.artifacts.specs import (
    ArtifactContentValidationError,
    ArtifactStateValidationError,
    get_event_action_triggers_follow_up,
    get_event_actions,
    get_event_schema,
)
from framework.artifacts.summarizers import get_summarizer
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_review_markers import resolve_review_marker_for_action
from framework.services.artifact_service import (
    ARTIFACT_WRITE_ACCESS_LEVEL,
    ArtifactContentPermissionError,
    ArtifactService,
    ArtifactStatePermissionError,
)
from framework.utils.async_tasks import fire_and_forget
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()


async def _require_artifact(artifact_id: str) -> ArtifactData:
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return artifact


async def _write_action_context_if_transitioned(
    artifact: ArtifactData,
    old_state: dict[str, Any],
    new_state: dict[str, Any],
) -> None:
    """Write system event parts for any artifact actions whose truthiness flipped.

    Compares old_state vs new_state and writes on EITHER direction — falsy
    to truthy (the user did X) and truthy to falsy (the user undid X). The
    summary records the new value under ``value`` so the agent can tell
    which transition it was. One slot per (artifact, action): repeated
    flips overwrite, so the context always reflects the current state.

    The artifact state itself is already persisted before this fires;
    ``write_artifact_action_part`` swallows ``add_system_event_part``
    failures internally with structured logging so a DB hiccup writing
    the LLM-context event doesn't turn a successful action into a 500.
    Programming errors (e.g. spec lookup / summarizer failure) still
    propagate.
    """
    db = await get_database()
    spec = await _lookup_artifact(db, artifact.artifact_type)
    if not spec or not spec.actions:
        return
    summarizer = get_summarizer(spec.summarizer_name)
    for action_name, timestamp_key in spec.actions.items():
        new_value = new_state.get(action_name)
        old_value = old_state.get(action_name)
        if bool(new_value) == bool(old_value):
            continue
        content_dict = artifact.content if isinstance(artifact.content, dict) else {}
        summary_dict = summarizer(content_dict)
        timestamp = new_state.get(timestamp_key) if timestamp_key else None
        if summary_dict and isinstance(summary_dict, dict):
            summary_dict["action"] = action_name
            summary_dict["value"] = bool(new_value)
            if timestamp:
                summary_dict["at"] = str(timestamp)
        summary = json.dumps(summary_dict, ensure_ascii=False, default=str) if summary_dict else spec.label
        await write_artifact_action_part(
            conversation_id=artifact.conversation_id,
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            label=spec.label,
            action_name=action_name,
            timestamp=str(timestamp) if timestamp else None,
            summary=summary,
        )


router = APIRouter(prefix="/artifacts", tags=["artifacts"])
_CREATE_TASK_LOCKS: dict[str, asyncio.Lock] = {}
_CREATE_TASK_LOCKS_GUARD = asyncio.Lock()
_SCHEDULE_MEETING_LOCKS: dict[str, asyncio.Lock] = {}
_SCHEDULE_MEETING_LOCKS_GUARD = asyncio.Lock()
_CREATING_STALE_SECONDS = 300


def _is_stale_in_progress(timestamp: Any) -> bool:
    """True when an in-progress claim is missing/unparseable or older than the stale window."""
    if not timestamp:
        return True
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(str(timestamp))).total_seconds()
    except (ValueError, TypeError):
        return True
    return elapsed >= _CREATING_STALE_SECONDS


# Upper bound on the serialized JSON body of an artifact-action summary.
# Every action writes a durable system event the LLM replays verbatim, so
# large summaries inflate every subsequent turn. 16 KB is generous for the
# shape multi-event artifacts produce (field deltas, task names) while still
# bounding authenticated-user write volume.
_MAX_ACTION_SUMMARY_BYTES = 16 * 1024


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


class ArtifactStateUpdate(BaseModel):
    """Request body for updating artifact state."""

    state: dict[str, Any]


class ArtifactContentUpdate(BaseModel):
    """Request body for updating artifact content."""

    content: dict[str, Any]


class ArtifactActionRequest(BaseModel):
    """Request body for recording a user action against a multi-event artifact."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    # Shape mirrors ``framework.artifacts.specs._NAME_PATTERN`` so server-side
    # and client-side inputs use the same action-name grammar. ``max_length``
    # matches the spec's cap.
    action_name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_]+$")
    # ``event_id`` is appended to the content-addressed ``part_id``:
    #   ctx_action_{artifact_id}_{action_name}_{event_id}
    # With artifact_id ~16 chars and action_name max 64, capping event_id at
    # 128 keeps the total safely under ``conversation_parts.id`` VARCHAR(255).
    event_id: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    summary: dict[str, Any]
    # Optional ISO-8601 timestamp (date or date-time). Pattern is conservative:
    # it rejects characters that would break the ``at="..."`` XML attribute.
    at: str | None = Field(default=None, max_length=64, pattern=r"^[0-9T:\-+.Z ]+$")


class ArtifactActionResponse(BaseModel):
    """Response confirming a recorded artifact action."""

    ok: bool
    part_id: str
    triggers_follow_up: bool = False
    follow_up_part_id: str | None = None


def _validate_action_summary(
    *,
    artifact_type: str,
    action_name: str,
    summary: dict[str, Any],
) -> dict[str, Any]:
    """Validate event-action summaries against their declared Pydantic schema."""
    schema = get_event_schema(artifact_type, action_name)
    if schema is None:
        return summary

    try:
        model = schema.model_validate(summary)
    except ValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": (
                    f"Summary for action '{action_name}' on artifact type "
                    f"'{artifact_type}' does not match its declared schema."
                ),
                "errors": exc.errors(),
            },
        ) from exc
    return model.model_dump(mode="json")


def _serialize_action_summary(summary: dict[str, Any]) -> str:
    summary_text = json.dumps(summary, ensure_ascii=False, default=str)
    summary_bytes = len(summary_text.encode("utf-8"))
    if summary_bytes > _MAX_ACTION_SUMMARY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Artifact action summary exceeds {_MAX_ACTION_SUMMARY_BYTES} bytes "
                f"(received {summary_bytes}). Trim the payload."
            ),
        )
    return summary_text


def _queue_artifact_action_follow_up(
    *,
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    action_part_id: str,
    summary: dict[str, Any],
) -> str:
    """Queue a background agent response for an action that asks for one."""
    seed_part_id = artifact_action_follow_up_part_id(
        artifact_id=artifact_id,
        action_name=action_name,
        event_id=event_id,
    )
    fire_and_forget(
        trigger_artifact_action_follow_up(
            conversation_id=conversation_id,
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            label=label,
            action_name=action_name,
            event_id=event_id,
            action_part_id=action_part_id,
            summary=summary,
            seed_part_id=seed_part_id,
        ),
        description=f"artifact action follow-up ({artifact_type}.{action_name})",
    )
    return seed_part_id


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
    priority: Literal["high", "medium", "low"] | None = None
    assignees: list[TaskAssigneeInput] | None = None
    record: TaskRecordInput | None = None


class CreateTaskFromArtifactResponse(BaseModel):
    """Response for creating a task from artifact content."""

    success: bool
    message: str | None = None
    error: str | None = None
    task_uuid: str | None = None


class ScheduleMeetingFromArtifactRequest(BaseModel):
    """Request body for scheduling a meeting from a draft_meeting_invite artifact.

    Field names mirror the ``create_meeting`` tool signature so the endpoint
    is a thin pass-through. Pydantic's ``populate_by_name`` lets the SPA
    submit camelCase identifiers (``startDateTime``) directly.

    ``extra="forbid"`` rejects unknown keys with a 422 so misnamed attendee
    fields (e.g. ``attendeeEmails``) surface immediately instead of being
    silently dropped and scheduling a meeting with no invitees.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    name: str
    start_date_time: str
    end_date_time: str
    timezone: str | None = None
    description: str | None = None
    attendees: list[str] | None = None
    # Authoritative attachment file_ids live on ``artifact.content.attachments``
    # (materialized by the streaming middleware from ``art_id`` references).
    # This field is declared so the SPA payload — which echoes the artifact
    # content for symmetry — is accepted rather than silently dropped by
    # Pydantic. The endpoint reads from ``artifact.content`` regardless.
    attachments: list[dict[str, Any]] | None = None

    @field_validator("attendees", mode="before")
    @classmethod
    def _coerce_attendees(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            return [piece.strip() for piece in value.split(",") if piece.strip()]
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        raise ValueError("attendees must be a list of strings or a comma-separated string")


class ScheduleMeetingFromArtifactResponse(BaseModel):
    """Response for scheduling a meeting from artifact content."""

    success: bool
    message: str | None = None
    error: str | None = None
    meeting_uuid: str | None = None
    meeting_link: str | None = None


class ArtifactResponse(BaseModel):
    """Response model for artifact data."""

    id: str
    conversation_id: str
    artifact_type: str
    content: dict[str, Any]
    state: dict[str, Any]
    # Backend-computed display preview: ``{"title": str, "subtitle": str?, ...}``.
    # Frontends read ``preview.title`` / ``preview.subtitle`` directly for the
    # inline card chip so the title/subtitle contract stays owned by the
    # artifact's summarizer. ``None`` when no summarizer is registered for
    # the type (tenant-created types without a framework definition) or the
    # summarizer returned falsy.
    preview: dict[str, Any] | None = None
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


def _artifact_to_response(artifact: ArtifactData) -> ArtifactResponse:
    """Convert ArtifactData to API response.

    Computes the display ``preview`` inline so every response surface
    (GET, PATCH /state, PATCH /content, list) carries a consistent
    chip-ready payload. The summarizer runs per call — that's cheap
    (dict manipulation) and keeps the preview fresh against the latest
    content without a stale-cache story.

    If the summarizer raises ``ValueError`` / ``TypeError`` (malformed
    summarizer output detected by ``validate_preview``), we log + return
    the response without a preview rather than fail the request — the
    frontend has a fallback and a blank chip beats a 500 on an otherwise
    healthy artifact fetch. Other exceptions bubble as summarizer bugs.
    """
    try:
        preview = compute_artifact_preview(artifact.artifact_type, artifact.content)
    except (ValueError, TypeError):
        logger.warning(
            f"Artifact preview computation failed for type={artifact.artifact_type!r}; "
            "returning response without preview.",
            event="artifact.preview.validation_failed",
            data={"artifact_id": artifact.id, "artifact_type": artifact.artifact_type},
            exc_info=True,
        )
        preview = None
    return ArtifactResponse(
        id=artifact.id,
        conversation_id=artifact.conversation_id,
        artifact_type=artifact.artifact_type,
        content=artifact.content,
        state=artifact.state,
        preview=preview,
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


async def _get_schedule_meeting_lock(artifact_id: str) -> asyncio.Lock:
    """Get (or create) a process-local lock for meeting scheduling per artifact."""
    async with _SCHEDULE_MEETING_LOCKS_GUARD:
        existing_lock = _SCHEDULE_MEETING_LOCKS.get(artifact_id)
        if existing_lock is not None:
            return existing_lock
        created_lock = asyncio.Lock()
        _SCHEDULE_MEETING_LOCKS[artifact_id] = created_lock
        return created_lock


@router.get("/types", dependencies=[Depends(get_current_user)])
async def list_artifact_types() -> list[dict]:
    """Return artifact type specs for frontend rendering config.

    Auth dependency is required so the Auth0 middleware populates the
    tenant ContextVar before ``get_database()`` resolves the per-tenant
    DB. Without it the endpoint 500s with ``RuntimeError: Tenant is
    required`` and FastAPI emits the response without CORS headers,
    surfacing in the SPA as a misleading CORS failure.
    """
    db = await get_database()
    result = []
    for spec in await _list_artifacts(db=db):
        runtime_config = get_artifact_runtime_config(spec.name, supports_streaming=spec.supports_streaming)
        action_surface = resolve_artifact_action_surface(spec.name, spec.actions)
        result.append(
            {
                "id": spec.id,
                "name": spec.name,
                "label": spec.label,
                "inlineTitle": spec.inline_title,
                "icon": spec.icon,
                "inProgressStatus": spec.in_progress_status,
                "defaultStatus": spec.default_status,
                "displayMode": spec.display_mode,
                "requiresReview": spec.requires_review,
                "reviewResolvesOn": list(spec.review_resolves_on),
                "actions": action_surface.actions,
                "actionNames": list(action_surface.action_names),
                "actionMetadata": action_surface.action_metadata,
                "backendActions": list(action_surface.backend_actions),
                "supportsStreaming": spec.supports_streaming,
                "autoOpen": runtime_config["auto_open"],
                "streamProgress": runtime_config["stream_progress"],
                "streamResult": runtime_config["stream_result"],
            }
        )
    return result


@router.get("/{artifact_id}", response_model=ArtifactResponse)
async def get_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Get an artifact by ID.

    Returns the artifact data including content and current state.
    """
    artifact = await _require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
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
    try:
        artifact, previous_state = await ArtifactService.update_artifact_state_for_user_with_previous(
            artifact_id=artifact_id,
            state=body.state,
            user_id=current_user.auth0_user_id,
        )
    except ArtifactStatePermissionError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": str(exc),
                "forbidden_keys": exc.forbidden_keys,
            },
        ) from exc
    except ArtifactStateValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": str(exc),
                "errors": exc.errors,
            },
        ) from exc

    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await _write_action_context_if_transitioned(artifact, previous_state, artifact.state)

    return _artifact_to_response(artifact)


@router.post("/{artifact_id}/action", response_model=ArtifactActionResponse, response_model_exclude_none=True)
async def record_artifact_action(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactActionRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ArtifactActionResponse:
    """Record a user action against a multi-event artifact.

    For terminal-action artifacts (e.g. ``draft_email``'s ``sent``), the
    state-diff path in ``PATCH /state`` is sufficient — one action fires
    once, upserting a single system-event slot. This endpoint supports
    artifacts whose users produce multiple events over time (e.g. a tasks
    table where a user creates, edits, or deletes rows): each event carries
    a client-generated ``eventId`` so its system-event part is
    independently addressable and re-delivery is idempotent.

    ``actionName`` must be declared in the artifact type's ``actions`` spec —
    otherwise the agent prompt never taught the action and replay metadata
    won't route it. ``summary`` is JSON-serialized into the
    ``<artifact_action>`` body the agent sees on the next turn.
    """
    artifact = await _require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    db = await get_database()
    spec = await _lookup_artifact(db, artifact.artifact_type)
    if not spec:
        raise HTTPException(
            status_code=500,
            detail=f"Artifact type '{artifact.artifact_type}' is not registered in this tenant.",
        )
    declared_state = set((spec.actions or {}).keys())
    declared_events = get_event_actions(artifact.artifact_type)
    if body.action_name not in (declared_state | declared_events):
        declared = ", ".join(sorted(declared_state | declared_events)) or "(none)"
        raise HTTPException(
            status_code=400,
            detail=(
                f"Action '{body.action_name}' is not declared on artifact type "
                f"'{artifact.artifact_type}'. Declared actions: {declared}"
            ),
        )

    summary = body.summary
    _serialize_action_summary(summary)
    summary = _validate_action_summary(
        artifact_type=artifact.artifact_type,
        action_name=body.action_name,
        summary=summary,
    )
    summary_text = _serialize_action_summary(summary)
    part_id = await write_artifact_action_part(
        conversation_id=artifact.conversation_id,
        artifact_id=artifact.id,
        artifact_type=artifact.artifact_type,
        label=spec.label,
        action_name=body.action_name,
        timestamp=body.at,
        summary=summary_text,
        unique_suffix=body.event_id,
    )
    await resolve_review_marker_for_action(artifact, body.action_name)

    triggers_follow_up = get_event_action_triggers_follow_up(artifact.artifact_type, body.action_name)
    follow_up_part_id = None
    if triggers_follow_up:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        follow_up_part_id = _queue_artifact_action_follow_up(
            conversation_id=artifact.conversation_id,
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            label=spec.label,
            action_name=body.action_name,
            event_id=body.event_id,
            action_part_id=part_id,
            summary=summary,
        )

    return ArtifactActionResponse(
        ok=True,
        part_id=part_id,
        triggers_follow_up=triggers_follow_up,
        follow_up_part_id=follow_up_part_id,
    )


@router.patch("/{artifact_id}/content", response_model=ArtifactResponse)
async def update_artifact_content(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactContentUpdate = Body(...),
    current_user: Auth0User = Depends(get_current_user),
) -> ArtifactResponse:
    """Replace an artifact's content.

    This endpoint supports inline editing for artifact-backed UI components.
    """
    try:
        updated = await ArtifactService.update_artifact_content_for_user(
            artifact_id=artifact_id,
            content=body.content,
            updated_by_part_id=current_user.auth0_user_id,
            user_id=current_user.auth0_user_id,
        )
    except ArtifactContentPermissionError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": str(exc),
                "forbidden_keys": exc.forbidden_keys,
            },
        ) from exc
    except ArtifactContentValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={
                "message": str(exc),
                "errors": exc.errors,
            },
        ) from exc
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
    output_format: Literal["docx"] = Query("docx", alias="format", description="Export format"),
    current_user: Auth0User = Depends(get_current_user),
) -> Response:
    """Download a report artifact as DOCX.

    Converts the report's Markdown content to the requested format.
    Currently supports DOCX.
    """
    artifact = await _require_artifact(artifact_id)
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

        docx_bytes = await markdown_to_docx(markdown, title=title, tenant=current_user.tenant_name)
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
    artifacts = [
        artifact for artifact in artifacts if not ArtifactService.is_internal_artifact_type(artifact.artifact_type)
    ]

    return [_artifact_to_response(a) for a in artifacts]


@router.post("/{artifact_id}/create-task", response_model=CreateTaskFromArtifactResponse)
async def create_task_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: CreateTaskFromArtifactRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> CreateTaskFromArtifactResponse:
    """Create a task from a draft_task artifact and persist creation state."""
    artifact_for_authz = await _require_artifact(artifact_id)

    await require_conversation_access(
        artifact_for_authz.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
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
            artifact = await _require_artifact(artifact_id)

            artifact_state = artifact.state if isinstance(artifact.state, dict) else {}
            if artifact_state.get("created"):
                return CreateTaskFromArtifactResponse(
                    success=False,
                    error="Task has already been created from this draft",
                    task_uuid=artifact_state.get("task_uuid"),
                )
            expected_state: dict[str, Any] = {
                "created": artifact_state.get("created"),
                "creating": artifact_state.get("creating"),
            }
            if artifact_state.get("creating"):
                creating_at = artifact_state.get("creating_at")
                if not _is_stale_in_progress(creating_at):
                    return CreateTaskFromArtifactResponse(
                        success=False,
                        error="Task creation is already in progress for this draft",
                        task_uuid=artifact_state.get("task_uuid"),
                    )
                logger.warning(
                    f"Stale creating state for artifact_id={artifact_id} "
                    f"(creating_at={creating_at}), allowing re-creation"
                )
                expected_state["creating_at"] = creating_at

            now_iso = datetime.now(timezone.utc).isoformat()
            creating_state, latest_state, claimed = await ArtifactService.update_artifact_state_if_matches(
                artifact_id,
                {
                    "creating": True,
                    "creating_at": now_iso,
                },
                expected_state,
            )
            if creating_state is None:
                raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
            if not claimed:
                if latest_state.get("created"):
                    return CreateTaskFromArtifactResponse(
                        success=False,
                        error="Task has already been created from this draft",
                        task_uuid=latest_state.get("task_uuid"),
                    )
                return CreateTaskFromArtifactResponse(
                    success=False,
                    error="Task creation is already in progress for this draft",
                    task_uuid=latest_state.get("task_uuid"),
                )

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
                        f"Failed to clear creating state for artifact_id={artifact_id}",
                        exc_info=True,
                    )

            created_task_uuid: str | None = None
            try:
                await _set_request_tool_context(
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
                if body.priority:
                    input_payload["priority"] = body.priority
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
                    f"Failed to create task from artifact artifact_id={artifact_id} "
                    f"user_id={current_user.auth0_user_id}",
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


@router.post("/{artifact_id}/schedule-meeting", response_model=ScheduleMeetingFromArtifactResponse)
async def schedule_meeting_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ScheduleMeetingFromArtifactRequest = Body(...),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ScheduleMeetingFromArtifactResponse:
    """Schedule a calendar meeting from a draft_meeting_invite artifact.

    Calls the ``create_meeting`` tool with the user-edited fields, then flips
    the artifact's ``state.scheduled`` so the SPA renders the post-schedule
    view (and the agent sees the action on the next turn).

    Idempotent: if ``state.scheduled`` is already true the existing meeting
    UUID/link are returned without a second calendar write. The whole
    read-check-create-write flow is serialized per artifact via a
    process-local ``asyncio.Lock`` (mirrors ``create_task_from_artifact``)
    so two concurrent clicks cannot both observe ``scheduled=False`` and
    each fire a calendar invite.
    """
    artifact_for_authz = await _require_artifact(artifact_id)

    await require_conversation_access(
        artifact_for_authz.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    if artifact_for_authz.artifact_type != "draft_meeting_invite":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_meeting_invite artifact",
        )

    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Meeting name is required")

    scheduling_lock = await _get_schedule_meeting_lock(artifact_id)
    try:
        async with scheduling_lock:
            artifact = await _require_artifact(artifact_id)

            artifact_state = artifact.state if isinstance(artifact.state, dict) else {}
            if artifact_state.get("scheduled"):
                return ScheduleMeetingFromArtifactResponse(
                    success=False,
                    error="Meeting has already been scheduled from this draft",
                    meeting_uuid=artifact_state.get("meeting_uuid"),
                    meeting_link=artifact_state.get("meeting_link"),
                )
            expected_state: dict[str, Any] = {
                "scheduled": artifact_state.get("scheduled"),
                "scheduling": artifact_state.get("scheduling"),
            }
            if artifact_state.get("scheduling"):
                scheduling_at = artifact_state.get("scheduling_at")
                if not _is_stale_in_progress(scheduling_at):
                    return ScheduleMeetingFromArtifactResponse(
                        success=False,
                        error="Meeting scheduling is already in progress for this draft",
                        meeting_uuid=artifact_state.get("meeting_uuid"),
                        meeting_link=artifact_state.get("meeting_link"),
                    )
                logger.warning(
                    f"Stale scheduling state for artifact_id={artifact_id} "
                    f"(scheduling_at={scheduling_at}), allowing re-scheduling"
                )
                expected_state["scheduling_at"] = scheduling_at

            now_iso = datetime.now(timezone.utc).isoformat()
            scheduling_state, latest_state, claimed = await ArtifactService.update_artifact_state_if_matches(
                artifact_id,
                {
                    "scheduling": True,
                    "scheduling_at": now_iso,
                },
                expected_state,
            )
            if scheduling_state is None:
                raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
            if not claimed:
                if latest_state.get("scheduled"):
                    return ScheduleMeetingFromArtifactResponse(
                        success=False,
                        error="Meeting has already been scheduled from this draft",
                        meeting_uuid=latest_state.get("meeting_uuid"),
                        meeting_link=latest_state.get("meeting_link"),
                    )
                return ScheduleMeetingFromArtifactResponse(
                    success=False,
                    error="Meeting scheduling is already in progress for this draft",
                    meeting_uuid=latest_state.get("meeting_uuid"),
                    meeting_link=latest_state.get("meeting_link"),
                )

            async def _clear_scheduling_flag() -> None:
                try:
                    await ArtifactService.update_artifact_state(
                        artifact_id,
                        {
                            "scheduling": False,
                            "schedule_failed_at": datetime.now(timezone.utc).isoformat(),
                        },
                    )
                except (RuntimeError, OSError):
                    logger.warning(
                        f"Failed to clear scheduling state for artifact_id={artifact_id}",
                        exc_info=True,
                    )

            scheduled_meeting_uuid: str | None = None
            try:
                # Web-request entry points must seed the tool-context ContextVars
                # (``framework.context.tool_context.current_tenant_id`` etc.) that
                # ``execute_graphql`` reads. The auth middleware only sets the
                # database-connection ContextVar, so without this call the downstream
                # ``create_meeting`` GraphQL request would 500. Same regression PR #560
                # fixed for the DOCX-export path.
                await _set_request_tool_context(current_user=current_user, credentials=credentials)

                # Import lazily — the tools package pulls in heavy graph + LLM modules
                # at import time; deferring keeps cold-start cost off the artifacts
                # router for tenants that never schedule meetings.
                from tools.meetings.meetings_tools import create_meeting

                artifact_content = artifact.content if isinstance(artifact.content, dict) else {}
                content_attachments = artifact_content.get("attachments")
                attachments = content_attachments if isinstance(content_attachments, list) else None

                result = await create_meeting(
                    name=name,
                    startDateTime=body.start_date_time,
                    endDateTime=body.end_date_time,
                    timezone=body.timezone,
                    description=body.description,
                    attendeeEmails=body.attendees,
                    attachments=attachments,
                )

                meeting = result.get("meeting") if isinstance(result, dict) else None
                if not isinstance(meeting, dict):
                    await _clear_scheduling_flag()
                    return ScheduleMeetingFromArtifactResponse(
                        success=False,
                        error="Meeting scheduling failed: invalid backend response",
                    )

                meeting_uuid_raw = meeting.get("uuid")
                meeting_uuid = (
                    meeting_uuid_raw.strip() if isinstance(meeting_uuid_raw, str) and meeting_uuid_raw.strip() else None
                )
                if meeting_uuid is None:
                    await _clear_scheduling_flag()
                    return ScheduleMeetingFromArtifactResponse(
                        success=False,
                        error="Meeting scheduling failed: missing meeting UUID",
                    )
                scheduled_meeting_uuid = meeting_uuid

                meeting_link_raw = meeting.get("meeting_link")
                meeting_link = (
                    meeting_link_raw.strip() if isinstance(meeting_link_raw, str) and meeting_link_raw.strip() else None
                )

                scheduled_state: dict[str, Any] = {
                    "scheduled": True,
                    "scheduled_at": datetime.now(timezone.utc).isoformat(),
                    "meeting_uuid": meeting_uuid,
                    "meeting_link": meeting_link,
                    "scheduling": False,
                }
                updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
                    artifact_id,
                    scheduled_state,
                )
                if updated_artifact is None:
                    raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

                await _write_action_context_if_transitioned(
                    updated_artifact,
                    previous_state,
                    updated_artifact.state,
                )

                return ScheduleMeetingFromArtifactResponse(
                    success=True,
                    message="Meeting scheduled successfully",
                    meeting_uuid=meeting_uuid,
                    meeting_link=meeting_link,
                )
            except HTTPException:
                if scheduled_meeting_uuid is None:
                    await _clear_scheduling_flag()
                raise
            except Exception:
                if scheduled_meeting_uuid is None:
                    await _clear_scheduling_flag()
                logger.error(
                    f"Failed to schedule meeting from artifact artifact_id={artifact_id} "
                    f"user_id={current_user.auth0_user_id}",
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail="Failed to schedule meeting from artifact") from None
    finally:
        # Cleanup stale lock entries after all code paths; only remove if this
        # exact lock is currently stored and not held by another waiter/owner.
        async with _SCHEDULE_MEETING_LOCKS_GUARD:
            current = _SCHEDULE_MEETING_LOCKS.get(artifact_id)
            if current is scheduling_lock and not scheduling_lock.locked():
                _SCHEDULE_MEETING_LOCKS.pop(artifact_id, None)


register_artifact_action_routes(router)
