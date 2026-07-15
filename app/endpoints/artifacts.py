"""
Artifact Endpoints for managing interactive UI component artifacts.
"""

import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
import json
from typing import Any, Literal, Self

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, status
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.endpoints.artifact_action_routes import register_artifact_action_routes
from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from app.endpoints.shared import get_artifact_lock, release_artifact_lock
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from framework.artifacts import get_artifact as _lookup_artifact, list_artifacts as _list_artifacts
from framework.artifacts.action_metadata import resolve_artifact_action_surface
from framework.artifacts.context_writer import write_artifact_action_part
from framework.artifacts.defaults import get_artifact_runtime_config
from framework.artifacts.follow_up import ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY, artifact_action_follow_up_part_id
from framework.artifacts.preview import compute_artifact_preview
from framework.artifacts.specs import (
    ArtifactContentValidationError,
    ArtifactStateValidationError,
    get_event_action_triggers_follow_up,
    get_event_actions,
    get_event_schema,
)
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.exceptions import OptimisticLockError, ToolError
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.security.redaction import redact_text
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_review_markers import resolve_review_marker_for_action
from framework.services.artifact_service import (
    ARTIFACT_WRITE_ACCESS_LEVEL,
    ArtifactContentPermissionError,
    ArtifactService,
    ArtifactStatePermissionError,
)
from framework.services.outbox_handlers import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
    HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
)
from framework.services.outbox_service import enqueue_outbox
from framework.utils.graphql_helper import execute_graphql
from tools.internal.plan_update import (
    MAX_PLAN_UPDATES,
    PlanStepNotFoundError,
    UserPlanOpError,
    UserStepUpdate,
)

logger = get_logger()


async def _require_artifact(artifact_id: str) -> ArtifactData:
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return artifact


router = APIRouter(prefix="/artifacts", tags=["artifacts"])
_CREATE_TASK_LOCKS: dict[str, asyncio.Lock] = {}
_CREATE_TASK_LOCKS_GUARD = asyncio.Lock()
_SCHEDULE_MEETING_LOCKS: dict[str, asyncio.Lock] = {}
_SCHEDULE_MEETING_LOCKS_GUARD = asyncio.Lock()
_CREATING_STALE_SECONDS = 300
_MAX_ARTIFACT_STATE_UPDATE_BYTES = 16 * 1024


def _is_stale_in_progress(timestamp: Any) -> bool:
    """True when an in-progress claim is missing/unparseable or older than the stale window."""
    if not timestamp:
        return True
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(str(timestamp))).total_seconds()
    except (ValueError, TypeError):
        return True
    return elapsed >= _CREATING_STALE_SECONDS


async def _claim_backend_artifact_action(
    artifact_id: str,
    *,
    completed_key: str,
    in_progress_key: str,
    in_progress_at_key: str,
    completed_response: Callable[[dict[str, Any]], Any],
    in_progress_response: Callable[[dict[str, Any]], Any],
) -> tuple[ArtifactData | None, Any | None]:
    artifact = await _require_artifact(artifact_id)
    artifact_state = artifact.state if isinstance(artifact.state, dict) else {}
    if artifact_state.get(completed_key):
        return None, completed_response(artifact_state)

    expected_state: dict[str, Any] = {
        completed_key: artifact_state.get(completed_key),
        in_progress_key: artifact_state.get(in_progress_key),
    }
    if artifact_state.get(in_progress_key):
        in_progress_at = artifact_state.get(in_progress_at_key)
        if not _is_stale_in_progress(in_progress_at):
            return None, in_progress_response(artifact_state)
        logger.warning(
            f"Stale {in_progress_key} state for artifact_id={artifact_id} "
            f"({in_progress_at_key}={in_progress_at}), allowing retry"
        )
        expected_state[in_progress_at_key] = in_progress_at

    now_iso = datetime.now(timezone.utc).isoformat()
    claimed_artifact, latest_state, claimed = await ArtifactService.update_artifact_state_if_matches(
        artifact_id,
        {
            in_progress_key: True,
            in_progress_at_key: now_iso,
        },
        expected_state,
    )
    if claimed_artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    if not claimed:
        if latest_state.get(completed_key):
            return None, completed_response(latest_state)
        return None, in_progress_response(latest_state)

    return claimed_artifact, None


async def _clear_backend_artifact_action_flag(
    artifact_id: str,
    *,
    in_progress_key: str,
    failed_at_key: str,
) -> None:
    try:
        await ArtifactService.update_artifact_state(
            artifact_id,
            {
                in_progress_key: False,
                failed_at_key: datetime.now(timezone.utc).isoformat(),
            },
        )
    except (RuntimeError, OSError, SQLAlchemyError):
        logger.warning(
            f"Failed to clear {in_progress_key} state for artifact_id={artifact_id}",
            exc_info=True,
        )


# Upper bound on the serialized JSON body of an artifact-action summary.
# Every action writes a durable system event the LLM replays verbatim, so
# large summaries inflate every subsequent turn. 16 KB is generous for the
# shape multi-event artifacts produce (field deltas, task names) while still
# bounding authenticated-user write volume.
_MAX_ACTION_SUMMARY_BYTES = 16 * 1024
_MAX_ACTION_EVENTS_PER_ARTIFACT_ACTION = 200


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


class PlanStepOp(UserStepUpdate):
    """A single step op on the content-update wire (camelCase: stepId, stepContent, newIndex).

    Inherits ``UserStepUpdate`` fields and validation (patterns, lengths, ``extra=forbid``)
    so the op vocabulary has one definition; only the wire casing differs from the
    snake_case the agent's ``update_plan`` tool uses.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class ArtifactContentUpdate(BaseModel):
    """Request body for updating artifact content.

    Carries exactly one of ``content`` (whole-content blob, any artifact type) or ``ops``
    (step-level ops for ``draft_plan``). Ops merge item-by-item on the server so a user
    edit to one step does not conflict with a concurrent write to another.

    ``expected_version`` is the optimistic-lock token for the ``content`` path only. The
    ``ops`` path re-reads fresh state and re-applies, so it is not version-gated (a 409
    surfaces only when an op targets a concurrently-removed step); any ``expectedVersion``
    sent alongside ``ops`` is ignored.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    content: dict[str, Any] | None = None
    ops: list[PlanStepOp] | None = Field(default=None, min_length=1, max_length=MAX_PLAN_UPDATES)
    expected_version: StrictInt | None = None

    @model_validator(mode="after")
    def _exactly_one_body(self) -> Self:
        if (self.content is None) == (self.ops is None):
            raise ValueError("Provide exactly one of 'content' or 'ops'")
        if self.ops is not None and self.expected_version is not None:
            raise ValueError("'expectedVersion' is only valid with 'content'")
        return self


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


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _artifact_action_part_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    return f"ctx_action_{artifact_id}_{action_name}_{event_id}"


async def _enforce_action_event_count_cap(
    *,
    conversation_id: str,
    artifact_id: str,
    action_name: str,
    event_id: str,
) -> bool:
    """Return false for an idempotent replay; raise if a new event would exceed the cap."""
    part_id = _artifact_action_part_id(artifact_id=artifact_id, action_name=action_name, event_id=event_id)
    prefix = f"ctx_action_{artifact_id}_{action_name}_"
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                """
                SELECT
                    EXISTS (
                        SELECT 1
                        FROM conversation_parts
                        WHERE conversation_id = :conversation_id
                          AND id = :part_id
                          AND replaced_at IS NULL
                    ) AS existing_event,
                    count(*) FILTER (
                        WHERE id LIKE :prefix_pattern ESCAPE '\\'
                    ) AS event_count
                FROM conversation_parts
                WHERE conversation_id = :conversation_id
                  AND part_type = 'system_event'
                  AND replaced_at IS NULL
                """
            ),
            {
                "conversation_id": conversation_id,
                "part_id": part_id,
                "prefix_pattern": f"{_escape_like_pattern(prefix)}%",
            },
        )
        row = result.one()
    if row.existing_event:
        return False
    if int(row.event_count or 0) >= _MAX_ACTION_EVENTS_PER_ARTIFACT_ACTION:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Artifact action '{action_name}' already has "
                f"{_MAX_ACTION_EVENTS_PER_ARTIFACT_ACTION} recorded events for artifact {artifact_id}."
            ),
        )
    return True


def _tool_error_message(exc: ToolError) -> str:
    raw = getattr(exc, "message", None) or str(exc)
    return redact_text(raw, max_chars=500)


async def _queue_artifact_action_follow_up(
    *,
    conversation_id: str,
    user_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    artifact_action_part_id: str,
    summary: dict[str, Any],
) -> str:
    """Queue a background agent response for an action that asks for one."""
    seed_part_id = artifact_action_follow_up_part_id(
        artifact_id=artifact_id,
        action_name=action_name,
        event_id=event_id,
    )
    await enqueue_outbox(
        HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
        {
            "conversation_id": conversation_id,
            "user_id": user_id,
            "artifact_id": artifact_id,
            "artifact_type": artifact_type,
            "label": label,
            "action_name": action_name,
            "event_id": event_id,
            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
            "summary": summary,
            "seed_part_id": seed_part_id,
        },
    )
    return seed_part_id


async def _queue_goal_progress_for_artifact_state_actions(
    *,
    conversation_id: str,
    action_events: list[dict[str, Any]],
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    source: str,
) -> None:
    if not action_events:
        return

    await _set_request_tool_context(current_user=current_user, credentials=credentials)
    for event in action_events:
        artifact_action_part_id = str(event["part_id"])
        await _try_queue_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            user_id=current_user.user_id,
            artifact_action_part_id=artifact_action_part_id,
            source=source,
        )


async def _try_queue_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
    source: str,
) -> None:
    try:
        await _queue_goal_progress_after_artifact_action(
            conversation_id=conversation_id,
            user_id=user_id,
            artifact_action_part_id=artifact_action_part_id,
        )
    except SQLAlchemyError:
        logger.warning(
            "Failed to queue goal progress after artifact action; artifact action already committed.",
            event="artifact.goal_progress.enqueue_failed",
            data={
                "conversation_id": conversation_id,
                ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
                "source": source,
            },
            exc_info=True,
        )
        safe_increment("artifact.goal_progress.enqueue_failed", tags=[f"source:{source}"])


async def _queue_goal_progress_after_artifact_action(
    *,
    conversation_id: str,
    user_id: str,
    artifact_action_part_id: str,
) -> None:
    await enqueue_outbox(
        HANDLER_GOAL_PROGRESS_AFTER_ARTIFACT_ACTION,
        {
            "conversation_id": conversation_id,
            "user_id": user_id,
            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: artifact_action_part_id,
        },
    )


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


class CreateLinearIssueFromArtifactResponse(BaseModel):
    success: bool
    issue_id: str
    identifier: str
    title: str
    url: str


class ScheduleMeetingFromArtifactRequest(BaseModel):
    """Request body for scheduling a meeting from a draft_meeting_invite artifact.

    The SPA payload uses camelCase JSON aliases (``startDateTime`` /
    ``attendeeEmails``), then this endpoint maps to the snake_case
    ``create_meeting`` tool signature. ``attendees`` remains accepted as the
    older artifact-content field name, but the endpoint does not split, trim, or
    drop values before calling the tool validator.

    ``extra="forbid"`` rejects unknown keys with a 422 so misnamed fields
    surface immediately instead of being silently dropped.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    name: str
    start_date_time: str
    end_date_time: str
    timezone: str | None = None
    description: str | None = None
    attendees: list[str] | None = None
    attendee_emails: list[str] | None = Field(default=None, alias="attendeeEmails")
    # Authoritative attachment file_ids live on ``artifact.content.attachments``
    # (materialized by the streaming middleware from ``art_id`` references).
    # This field is declared so the SPA payload — which echoes the artifact
    # content for symmetry — is accepted rather than silently dropped by
    # Pydantic. The endpoint reads from ``artifact.content`` regardless.
    attachments: list[dict[str, Any]] | None = None

    @model_validator(mode="after")
    def _reject_ambiguous_attendee_fields(self) -> Self:
        if self.attendees is not None and self.attendee_emails is not None:
            raise ValueError("Use either attendeeEmails or attendees, not both")
        return self

    def attendee_email_values(self) -> list[str] | None:
        return self.attendee_emails if self.attendee_emails is not None else self.attendees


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


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactResponse]
    total: int
    limit: int
    offset: int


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


_TASK_RECORD_TYPES = frozenset({"Account", "Opportunity", "Contact", "Lead"})


def _require_unpadded_task_value(value: str, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise HTTPException(status_code=400, detail=f"{field_name} must be a string")
    if not value:
        raise HTTPException(status_code=400, detail=f"{field_name} is required")
    stripped = value.strip()
    if value != stripped:
        if not stripped:
            raise HTTPException(status_code=400, detail=f"{field_name} is required")
        raise HTTPException(status_code=400, detail=f"{field_name} cannot contain surrounding whitespace")
    return value


def _optional_unpadded_task_value(value: str | None, *, field_name: str) -> str | None:
    if value is None or value == "":
        return None
    return _require_unpadded_task_value(value, field_name=field_name)


def _validate_task_record_type(record_type: str | None) -> str | None:
    if record_type is None:
        return None
    record_type = _require_unpadded_task_value(record_type, field_name="Task record type")
    if record_type not in _TASK_RECORD_TYPES:
        raise HTTPException(
            status_code=400,
            detail="Task record type must be one of Account, Opportunity, Contact, or Lead",
        )
    return record_type


def _create_task_input_payload(body: CreateTaskFromArtifactRequest, *, name: str) -> dict[str, Any]:
    input_payload: dict[str, Any] = {
        "name": name,
        "source": "syncly",
        "order": 0,
    }
    if body.description and body.description.strip():
        input_payload["description"] = body.description.strip()
    due_at = _optional_unpadded_task_value(body.due_at, field_name="Task dueAt")
    if due_at is not None:
        input_payload["dueAt"] = due_at
    if body.priority:
        input_payload["priority"] = body.priority
    if body.assignees:
        assignees_payload = [
            _require_unpadded_task_value(assignee.user_id, field_name="Assignee userId") for assignee in body.assignees
        ]
        if assignees_payload:
            input_payload["assignees"] = assignees_payload
    if body.record:
        record_id = _require_unpadded_task_value(body.record.id, field_name="Task record id")
        record_type = _validate_task_record_type(body.record.type)
        if record_type is None:
            raise HTTPException(status_code=400, detail="Task record type is required")
        input_payload["recordType"] = record_type
        input_payload["recordUuid"] = record_id
    return input_payload


@router.get("", response_model=ArtifactListResponse)
async def list_artifacts(
    artifact_type: str | None = Query(None),
    state: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ArtifactListResponse:
    if current_user.principal_kind != "human":
        raise HTTPException(status_code=403, detail="Artifact listing requires a user principal")
    artifacts, total = await ArtifactService.list_artifacts_for_user(
        current_user.user_id,
        artifact_type=artifact_type,
        state=state,
        limit=limit,
        offset=offset,
    )
    return ArtifactListResponse(
        artifacts=[_artifact_to_response(artifact) for artifact in artifacts],
        total=total,
        limit=limit,
        offset=offset,
    )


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
    # Availability gates new agent use, not rendering of artifacts already in
    # conversation history.
    for spec in await _list_artifacts(db=db, include_unavailable=True):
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ArtifactResponse:
    """Get an artifact by ID.

    Returns the artifact data including content and current state.
    """
    artifact = await _require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
    )

    return _artifact_to_response(artifact)


@router.delete("/{artifact_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> None:
    artifact = await _require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    if not await ArtifactService.delete_artifact(artifact_id):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return None


@router.patch("/{artifact_id}/state", response_model=ArtifactResponse)
async def update_artifact_state(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactStateUpdate = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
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
    encoded_state = json.dumps(body.state, ensure_ascii=False, separators=(",", ":")).encode()
    if len(encoded_state) > _MAX_ARTIFACT_STATE_UPDATE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Artifact state update cannot exceed {_MAX_ARTIFACT_STATE_UPDATE_BYTES} bytes",
        )

    try:
        artifact, action_events = await ArtifactService.update_artifact_state_for_user_with_action_events(
            artifact_id=artifact_id,
            state=body.state,
            user_id=current_user.user_id,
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

    await _queue_goal_progress_for_artifact_state_actions(
        conversation_id=artifact.conversation_id,
        action_events=action_events,
        current_user=current_user,
        credentials=credentials,
        source="state_patch",
    )

    return _artifact_to_response(artifact)


@router.post("/{artifact_id}/action", response_model=ArtifactActionResponse, response_model_exclude_none=True)
async def record_artifact_action(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactActionRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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

    ``actionName`` must be declared as an event action for the artifact type —
    otherwise the agent prompt never taught the event and replay metadata won't
    route it. State actions belong in ``PATCH /state`` so the artifact state
    and replay ledger update atomically. ``summary`` is JSON-serialized into
    the ``<artifact_action>`` body the agent sees on the next turn.
    """
    artifact = await _require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    db = await get_database()
    spec = await _lookup_artifact(db, artifact.artifact_type)
    if not spec:
        raise HTTPException(
            status_code=500,
            detail=f"Artifact type '{artifact.artifact_type}' is not registered in this tenant.",
        )
    declared_events = get_event_actions(artifact.artifact_type)
    if body.action_name not in declared_events:
        declared = ", ".join(sorted(declared_events)) or "(none)"
        raise HTTPException(
            status_code=400,
            detail=(
                f"Event action '{body.action_name}' is not declared on artifact type "
                f"'{artifact.artifact_type}'. Declared event actions: {declared}"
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
    is_new_action = await _enforce_action_event_count_cap(
        conversation_id=artifact.conversation_id,
        artifact_id=artifact.id,
        action_name=body.action_name,
        event_id=body.event_id,
    )
    triggers_follow_up = get_event_action_triggers_follow_up(artifact.artifact_type, body.action_name)
    if not is_new_action:
        follow_up_part_id = (
            artifact_action_follow_up_part_id(
                artifact_id=artifact.id,
                action_name=body.action_name,
                event_id=body.event_id,
            )
            if triggers_follow_up
            else None
        )
        return ArtifactActionResponse(
            ok=True,
            part_id=_artifact_action_part_id(
                artifact_id=artifact.id,
                action_name=body.action_name,
                event_id=body.event_id,
            ),
            triggers_follow_up=triggers_follow_up,
            follow_up_part_id=follow_up_part_id,
        )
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

    follow_up_part_id = None
    if triggers_follow_up:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        follow_up_part_id = await _queue_artifact_action_follow_up(
            conversation_id=artifact.conversation_id,
            user_id=current_user.user_id,
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            label=spec.label,
            action_name=body.action_name,
            event_id=body.event_id,
            artifact_action_part_id=part_id,
            summary=summary,
        )
    else:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        await _try_queue_goal_progress_after_artifact_action(
            conversation_id=artifact.conversation_id,
            user_id=current_user.user_id,
            artifact_action_part_id=part_id,
            source="event_action",
        )

    return ArtifactActionResponse(
        ok=True,
        part_id=part_id,
        triggers_follow_up=triggers_follow_up,
        follow_up_part_id=follow_up_part_id,
    )


async def _apply_plan_ops(
    artifact_id: str,
    ops: list[PlanStepOp],
    current_user: AuthenticatedPrincipal,
) -> ArtifactResponse:
    """Apply user-submitted step ops to a draft_plan and return the updated artifact.

    Ops re-apply to freshly re-read state under the content-version lock, so a 409 now
    means only a genuine same-step race (or a concurrently removed target).
    """
    try:
        updated = await ArtifactService.apply_plan_ops_for_user(
            artifact_id=artifact_id,
            updates=ops,
            updated_by_part_id=current_user.user_id,
            user_id=current_user.user_id,
        )
    except UserPlanOpError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PlanStepNotFoundError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except OptimisticLockError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    return _artifact_to_response(updated)


@router.patch("/{artifact_id}/content", response_model=ArtifactResponse)
async def update_artifact_content(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactContentUpdate = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ArtifactResponse:
    """Replace an artifact's content, or apply step-level ops to a draft_plan.

    This endpoint supports inline editing for artifact-backed UI components. A body may
    carry either ``content`` (whole-content blob) or ``ops`` (draft_plan step ops).
    """
    if body.ops is not None:
        return await _apply_plan_ops(artifact_id, body.ops, current_user)

    # ``_exactly_one_body`` guarantees content is present when ops is absent.
    assert body.content is not None
    try:
        updated = await ArtifactService.update_artifact_content_for_user(
            artifact_id=artifact_id,
            content=body.content,
            updated_by_part_id=current_user.user_id,
            user_id=current_user.user_id,
            expected_version=body.expected_version,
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
    except OptimisticLockError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    return _artifact_to_response(updated)


@router.get("/{artifact_id}/download")
async def download_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    output_format: Literal["docx", "pdf"] = Query("docx", alias="format", description="Export format"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> Response:
    artifact = await _require_artifact(artifact_id)

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
    )

    content = artifact.content if isinstance(artifact.content, dict) else {}
    markdown = content.get("content")
    title = str(content.get("title") or "Report")

    if not isinstance(markdown, str) or not markdown:
        raise HTTPException(status_code=400, detail="Artifact has no markdown content to export")

    safe_filename = "".join(c if c.isalnum() or c in " -_" else "_" for c in title).strip() or "Report"
    try:
        if output_format == "docx":
            from framework.services.docx_export import markdown_to_docx

            export_bytes = await markdown_to_docx(
                markdown,
                title=title,
                tenant=current_user.tenant_name,
                conversation_id=artifact.conversation_id,
            )
            media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        else:
            from framework.services.pdf_export import markdown_to_pdf

            export_bytes = await markdown_to_pdf(
                markdown,
                title=title,
                tenant=current_user.tenant_name,
                conversation_id=artifact.conversation_id,
            )
            media_type = "application/pdf"
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to convert artifact {artifact_id} to {output_format.upper()}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to convert artifact to {output_format.upper()}") from e

    return Response(
        content=export_bytes,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}.{output_format}"'},
    )


@router.get("/conversation/{conversation_id}", response_model=list[ArtifactResponse])
async def get_conversation_artifacts(
    conversation_id: str = Path(..., description="Conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[ArtifactResponse]:
    """Get all artifacts for a conversation.

    Returns artifacts ordered by creation time.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> CreateTaskFromArtifactResponse:
    """Create a task from a draft_task artifact and persist creation state."""
    artifact_for_authz = await _require_artifact(artifact_id)

    await require_conversation_access(
        artifact_for_authz.conversation_id,
        current_user.user_id,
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
    input_payload = _create_task_input_payload(body, name=name)

    creation_lock = await get_artifact_lock(
        artifact_id,
        locks=_CREATE_TASK_LOCKS,
        guard=_CREATE_TASK_LOCKS_GUARD,
    )
    try:
        async with creation_lock:

            def _created_response(state: dict[str, Any]) -> CreateTaskFromArtifactResponse:
                task_uuid = state.get("task_uuid")
                if not isinstance(task_uuid, str) or not task_uuid:
                    raise HTTPException(status_code=500, detail="task_uuid not set in created state")
                return CreateTaskFromArtifactResponse(
                    success=False,
                    error="Task has already been created from this draft",
                    task_uuid=task_uuid,
                )

            async def _clear_creating_flag() -> None:
                await _clear_backend_artifact_action_flag(
                    artifact_id,
                    in_progress_key="creating",
                    failed_at_key="create_failed_at",
                )

            claimed_artifact, early_response = await _claim_backend_artifact_action(
                artifact_id,
                completed_key="created",
                in_progress_key="creating",
                in_progress_at_key="creating_at",
                completed_response=_created_response,
                in_progress_response=lambda state: CreateTaskFromArtifactResponse(
                    success=False,
                    error="Task creation is already in progress for this draft",
                    task_uuid=state.get("task_uuid"),
                ),
            )
            if early_response is not None:
                return early_response
            assert claimed_artifact is not None

            created_task_uuid: str | None = None
            try:
                await _set_request_tool_context(
                    current_user=current_user,
                    credentials=credentials,
                )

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
                (
                    created_state,
                    action_events,
                ) = await ArtifactService.update_artifact_state_and_record_action_events_with_events(
                    artifact_id,
                    new_task_state,
                )
                if created_state is None:
                    raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
                await _queue_goal_progress_for_artifact_state_actions(
                    conversation_id=created_state.conversation_id,
                    action_events=action_events,
                    current_user=current_user,
                    credentials=credentials,
                    source="create_task",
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
                    f"Failed to create task from artifact artifact_id={artifact_id} user_id={current_user.user_id}",
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail="Failed to create task from artifact") from None
    finally:
        await release_artifact_lock(
            artifact_id,
            creation_lock,
            locks=_CREATE_TASK_LOCKS,
            guard=_CREATE_TASK_LOCKS_GUARD,
        )


@router.post("/{artifact_id}/create-linear-issue", response_model=CreateLinearIssueFromArtifactResponse)
async def create_linear_issue_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> CreateLinearIssueFromArtifactResponse:
    """Create a Linear issue directly from the latest persisted draft."""
    artifact = await _require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    if artifact.artifact_type != "draft_linear_issue":
        raise HTTPException(status_code=400, detail="Artifact is not a draft_linear_issue")
    # Every persisted write validates through DraftLinearIssueContent, so
    # stored content is either the pre-completion stub ({}) or a full schema
    # dump with every key present. A title (min length 1) marks the latter.
    content = artifact.content
    if not content.get("title"):
        raise HTTPException(status_code=400, detail="Linear issue draft has no title")
    title = content["title"]

    state = artifact.state
    if state.get("created"):
        return CreateLinearIssueFromArtifactResponse(
            success=True,
            issue_id=state["issue_id"],
            identifier=state["issue_identifier"],
            title=title,
            url=state["issue_url"],
        )
    if state.get("discarded"):
        raise HTTPException(status_code=409, detail="Linear issue draft was discarded")

    await _set_request_tool_context(current_user=current_user, credentials=credentials)

    def option_id(key: str) -> str | None:
        option = content[key]
        return option["id"] if option else None

    input_payload = {
        "requestKey": f"artifact:{artifact_id}",
        "title": title,
        "description": content["description"],
        "teamId": option_id("team"),
        "assigneeId": option_id("assignee"),
        "priority": content["priority"],
        "projectId": option_id("project"),
        "statusId": option_id("status"),
        "labelIds": [item["id"] for item in content["labels"]],
        "cycleId": option_id("cycle"),
        "dueDate": content["due_date"],
        "estimate": content["estimate"],
    }
    input_payload = {key: value for key, value in input_payload.items() if value is not None}
    try:
        result = await execute_graphql(
            "CreateLinearIssue",
            """mutation CreateLinearIssue($input: CreateLinearIssueInput!) {
              createLinearIssue(input: $input) { id identifier title url }
            }""",
            {"input": input_payload},
            tool_name="create_linear_issue_from_artifact",
        )
        issue = result["createLinearIssue"]
        now = datetime.now(timezone.utc).isoformat()
        updated, action_events = await ArtifactService.update_artifact_state_and_record_action_events_with_events(
            artifact_id,
            {
                "created": True,
                "created_at": now,
                "issue_id": issue["id"],
                "issue_identifier": issue["identifier"],
                "issue_url": issue["url"],
            },
        )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        await _queue_goal_progress_for_artifact_state_actions(
            conversation_id=updated.conversation_id,
            action_events=action_events,
            current_user=current_user,
            credentials=credentials,
            source="create_linear_issue",
        )
        return CreateLinearIssueFromArtifactResponse(
            success=True,
            issue_id=issue["id"],
            identifier=issue["identifier"],
            title=issue["title"],
            url=issue["url"],
        )
    except HTTPException:
        raise
    except Exception as error:  # noqa: BLE001 - translate the authenticated GraphQL boundary to HTTP.
        logger.warning(
            "Direct Linear artifact creation failed",
            event="artifacts.linear_issue.create_failed",
            data={"artifact_id": artifact_id, "error": redact_text(str(error), max_chars=500)},
        )
        raise HTTPException(status_code=502, detail="Failed to create Linear issue") from None


@router.post("/{artifact_id}/schedule-meeting", response_model=ScheduleMeetingFromArtifactResponse)
async def schedule_meeting_from_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ScheduleMeetingFromArtifactRequest = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
        current_user.user_id,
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

    scheduling_lock = await get_artifact_lock(
        artifact_id,
        locks=_SCHEDULE_MEETING_LOCKS,
        guard=_SCHEDULE_MEETING_LOCKS_GUARD,
    )
    try:
        async with scheduling_lock:

            def _scheduled_response(state: dict[str, Any]) -> ScheduleMeetingFromArtifactResponse:
                meeting_uuid = state.get("meeting_uuid")
                if not isinstance(meeting_uuid, str) or not meeting_uuid:
                    raise HTTPException(status_code=500, detail="meeting_uuid not set in scheduled state")
                return ScheduleMeetingFromArtifactResponse(
                    success=False,
                    error="Meeting has already been scheduled from this draft",
                    meeting_uuid=meeting_uuid,
                    meeting_link=state.get("meeting_link"),
                )

            async def _clear_scheduling_flag() -> None:
                await _clear_backend_artifact_action_flag(
                    artifact_id,
                    in_progress_key="scheduling",
                    failed_at_key="schedule_failed_at",
                )

            artifact, early_response = await _claim_backend_artifact_action(
                artifact_id,
                completed_key="scheduled",
                in_progress_key="scheduling",
                in_progress_at_key="scheduling_at",
                completed_response=_scheduled_response,
                in_progress_response=lambda state: ScheduleMeetingFromArtifactResponse(
                    success=False,
                    error="Meeting scheduling is already in progress for this draft",
                    meeting_uuid=state.get("meeting_uuid"),
                    meeting_link=state.get("meeting_link"),
                ),
            )
            if early_response is not None:
                return early_response
            assert artifact is not None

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
                    start_date_time=body.start_date_time,
                    end_date_time=body.end_date_time,
                    timezone=body.timezone,
                    description=body.description,
                    attendee_emails=body.attendee_email_values(),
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
                (
                    updated_artifact,
                    action_events,
                ) = await ArtifactService.update_artifact_state_and_record_action_events_with_events(
                    artifact_id,
                    scheduled_state,
                )
                if updated_artifact is None:
                    raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
                await _queue_goal_progress_for_artifact_state_actions(
                    conversation_id=updated_artifact.conversation_id,
                    action_events=action_events,
                    current_user=current_user,
                    credentials=credentials,
                    source="schedule_meeting",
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
            except ToolError as exc:
                if scheduled_meeting_uuid is None:
                    await _clear_scheduling_flag()
                return ScheduleMeetingFromArtifactResponse(
                    success=False,
                    error=_tool_error_message(exc),
                )
            except Exception:
                if scheduled_meeting_uuid is None:
                    await _clear_scheduling_flag()
                logger.error(
                    f"Failed to schedule meeting from artifact artifact_id={artifact_id} "
                    f"user_id={current_user.user_id}",
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail="Failed to schedule meeting from artifact") from None
    finally:
        await release_artifact_lock(
            artifact_id,
            scheduling_lock,
            locks=_SCHEDULE_MEETING_LOCKS,
            guard=_SCHEDULE_MEETING_LOCKS_GUARD,
        )


register_artifact_action_routes(router)
