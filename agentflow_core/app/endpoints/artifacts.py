"""
Artifact Endpoints for managing interactive UI component artifacts.
"""

import json
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Body, Depends, Path, Query, Request, status
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.endpoints.artifact_action_helpers import (
    queue_goal_progress_for_artifact_state_actions,
    require_artifact,
    try_queue_goal_progress_after_artifact_action as _try_queue_goal_progress_after_artifact_action,
)
from agentflow_core.app.endpoints.artifact_action_routes import register_artifact_action_routes
from agentflow_core.app.endpoints.artifact_response import (
    ArtifactResponse,
    artifact_to_response,
    artifacts_to_responses,
)
from agentflow_core.app.endpoints.download_headers import download_responses
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition, get_execution_principal
from agentflow_core.app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.request_context import (
    set_request_tool_context,
)
from agentflow_core.app.middleware.auth import get_current_user, security
from agentflow_core.artifacts import get_artifact as lookup_artifact
from agentflow_core.artifacts.artifact_review_markers import artifact_review_marker_projection
from agentflow_core.artifacts.artifact_service import (
    ARTIFACT_WRITE_ACCESS_LEVEL,
    ArtifactService,
    ArtifactStatePermissionError,
)
from agentflow_core.artifacts.context_writer import artifact_action_part_id, write_artifact_action_part
from agentflow_core.artifacts.custom_forms import FORM_SUBMITTED_ACTION, prepare_form_submission
from agentflow_core.artifacts.custom_requests import BUTTON_CLICKED_ACTION, ArtifactComponentCall, prepare_agent_call
from agentflow_core.artifacts.follow_up import ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY, artifact_action_follow_up_part_id
from agentflow_core.artifacts.plans import (
    MAX_PLAN_UPDATES,
    PlanStepNotFoundError,
    UserPlanOpError,
    UserStepUpdate,
)
from agentflow_core.artifacts.specs import (
    ArtifactContentValidationError,
    ArtifactStateValidationError,
    get_event_action_triggers_follow_up,
    get_event_actions,
    get_event_schema,
)
from agentflow_core.artifacts.writer import ArtifactContentPermissionError
from agentflow_core.attachments.docx_export import markdown_to_docx
from agentflow_core.attachments.pdf_export import markdown_to_pdf
from agentflow_core.context.tool_context import get_knowledge_base_scope
from agentflow_core.database.base import ArtifactCatalogChangedError, ArtifactContentConflict
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.outbox_contract import HANDLER_ARTIFACT_ACTION_FOLLOW_UP
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ArtifactActionEventLimitError, OptimisticLockError, ToolError
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution.scoped_runtime import runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_timestamp_cursor, encode_timestamp_cursor, listing_context
from agentflow_core.models.legacy_paging import DeprecatedOffset
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.knowledge_scope import KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.spreadsheets.export import CSV_CONTENT_TYPE, XLSX_CONTENT_TYPE, workbook_csv, workbook_xlsx

logger = get_logger()


router = APIRouter(
    prefix="/artifacts",
    tags=["artifacts"],
    dependencies=[Depends(bind_selected_scope_partition)],
)
_MAX_ARTIFACT_STATE_UPDATE_BYTES = 16 * 1024


# Upper bound on the serialized JSON body of an artifact-action summary.
# Every action writes a durable system event the LLM replays verbatim, so
# large summaries inflate every subsequent turn. 16 KB is generous for the
# shape multi-event artifacts produce (field deltas, task names) while still
# bounding authenticated-user write volume.
_MAX_ACTION_SUMMARY_BYTES = 16 * 1024
_MAX_ACTION_EVENTS_PER_ARTIFACT_ACTION = 200


class ArtifactStateUpdate(BaseModel):
    """Request body for updating artifact state."""

    state: dict[str, Any]


class ArtifactStateUpdateResponse(ArtifactResponse):
    """Artifact plus the exact review marker resolved by this write."""

    resolved_review_marker_id: str | None


class PlanStepOp(UserStepUpdate):
    """A single step op on the content-update wire (camelCase: stepId, stepContent, newIndex).

    Inherits ``UserStepUpdate`` fields and validation (patterns, lengths, ``extra=forbid``)
    so the op vocabulary has one definition; only the wire casing differs from the
    snake_case the agent's ``update_artifact`` tool uses.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class ArtifactContentUpdate(BaseModel):
    """Request body for updating artifact content.

    Carries exactly one of ``content`` (whole-content blob, any artifact type) or ``ops``
    (step-level ops for ``draft_plan``). Ops merge item-by-item on the server so a user
    edit to one step does not conflict with a concurrent write to another.

    ``expected_version`` is the optimistic-lock token for the ``content`` path only. The
    ``ops`` path re-reads fresh state and re-applies, so it is not version-gated (a 409
    surfaces only when an op targets a concurrently-removed step). Lock tokens alongside
    ``ops`` are rejected.

    ``expected_updated_at`` instead echoes the API's opaque ``updated_at`` string for
    data without an embedded version. It is checked under the same row lock; clients
    may send only one lock token and must refresh after a conflict.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    content: dict[str, Any] | None = None
    ops: list[PlanStepOp] | None = Field(default=None, min_length=1, max_length=MAX_PLAN_UPDATES)
    expected_version: StrictInt | None = None
    expected_updated_at: StrictStr | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def _exactly_one_body(self) -> Self:
        if (self.content is None) == (self.ops is None):
            raise ValueError("Provide exactly one of 'content' or 'ops'")
        if self.ops is not None and (self.expected_version is not None or self.expected_updated_at is not None):
            raise ValueError("Optimistic lock tokens are only valid with 'content'")
        if self.expected_version is not None and self.expected_updated_at is not None:
            raise ValueError("Provide only one of 'expectedVersion' or 'expectedUpdatedAt'")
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
        error_detail = {
            "message": (
                f"Summary for action '{action_name}' on artifact type "
                f"'{artifact_type}' does not match its declared schema."
            ),
            "errors": exc.errors(),
        }
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_SUMMARY_INVALID,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    return model.model_dump(mode="json")


def _serialize_action_summary(summary: dict[str, Any]) -> str:
    summary_text = json.dumps(summary, ensure_ascii=False, default=str)
    summary_bytes = len(summary_text.encode("utf-8"))
    if summary_bytes > _MAX_ACTION_SUMMARY_BYTES:
        raise ApiError(
            413,
            ErrorCode.REQUEST_TOO_LARGE,
            f"Artifact action summary exceeds {_MAX_ACTION_SUMMARY_BYTES} bytes "
            f"(received {summary_bytes}). Trim the payload.",
        )
    return summary_text


def _tool_error_message(exc: ToolError) -> str:
    raw = getattr(exc, "message", None) or str(exc)
    return redact_text(raw, max_chars=500)


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactResponse]
    total: int
    limit: int
    offset: DeprecatedOffset = 0
    next_cursor: str | None = None


@router.get("", response_model=ArtifactListResponse)
async def list_artifacts(
    artifact_type: str | None = Query(None),
    state: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=2048, description="next_cursor of the previous page"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ArtifactListResponse:
    """Artifacts in conversations the caller can read, newest first."""
    if current_user.principal_kind != "human":
        raise ApiError(403, ErrorCode.USER_PRINCIPAL_REQUIRED, "Artifact listing requires a user principal")
    skip = legacy_offset(offset, cursor)
    context = listing_context(
        listing="artifacts",
        tenant=current_user.tenant_name,
        caller=current_user.user_id,
        filters=[artifact_type, state],
    )
    try:
        after = decode_timestamp_cursor(cursor, context=context, field="created_at") if cursor is not None else None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, str(exc)) from exc
    artifacts, total = await ArtifactService.list_artifacts_for_user(
        current_user.user_id,
        artifact_type=artifact_type,
        state=state,
        limit=limit + 1,
        after=after,
        legacy_offset=skip,
    )
    next_cursor = None
    if len(artifacts) > limit:
        anchor = artifacts[limit - 1]
        if anchor.created_at is None:
            # artifact_instances.created_at is NOT NULL and orders the keyset, so this is a broken invariant.
            raise RuntimeError(f"Artifact {anchor.id} was listed without a creation time.")
        next_cursor = encode_timestamp_cursor(anchor.created_at, anchor.id, context=context, field="created_at")
    return ArtifactListResponse(
        artifacts=await artifacts_to_responses(artifacts[:limit]),
        total=total,
        limit=limit,
        offset=skip,
        next_cursor=next_cursor,
    )


@router.get("/{artifact_id}", response_model=ArtifactResponse)
async def get_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ArtifactResponse:
    """Get an artifact by ID.

    Returns the artifact data including content and current state.
    """
    artifact = await require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
    )

    return await artifact_to_response(artifact)


@router.delete("/{artifact_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[authorize(RESOURCE_ACCESS)])
async def delete_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> None:
    artifact = await require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    if not await ArtifactService.delete_artifact(artifact_id):
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")
    return None


@router.patch(
    "/{artifact_id}/state", response_model=ArtifactStateUpdateResponse, dependencies=[authorize(RESOURCE_ACCESS)]
)
async def update_artifact_state(
    http_request: Request,
    artifact_id: str = Path(..., description="Artifact ID"),
    body: ArtifactStateUpdate = Body(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> ArtifactStateUpdateResponse:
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
        raise ApiError(
            413,
            ErrorCode.REQUEST_TOO_LARGE,
            f"Artifact state update cannot exceed {_MAX_ARTIFACT_STATE_UPDATE_BYTES} bytes",
        )

    # Resolve every dependency needed by the post-commit goal wake before the
    # atomic state/action-event write. Otherwise a transient scope-provider
    # failure can strand a deterministic action event that a retry will not
    # recreate.
    execution_user = await get_execution_principal(http_request, current_user)
    await set_request_tool_context(current_user=execution_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(http_request, current_user)
    try:
        state_result = await ArtifactService.update_artifact_state_for_user_with_action_events(
            artifact_id=artifact_id,
            state=body.state,
            user_id=execution_user.user_id,
        )
        artifact, action_events, review_marker = state_result
    except ArtifactContentConflict as exc:
        raise ApiError(409, ErrorCode.ARTIFACT_CONTENT_CONFLICT, str(exc)) from exc
    except ArtifactStatePermissionError as exc:
        error_detail = {
            "message": str(exc),
            "forbidden_keys": exc.forbidden_keys,
        }
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_STATE_KEYS_FORBIDDEN,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except ArtifactStateValidationError as exc:
        error_detail = {
            "message": str(exc),
            "errors": exc.errors,
        }
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_STATE_INVALID,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc

    if not artifact:
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

    await queue_goal_progress_for_artifact_state_actions(
        conversation_id=artifact.conversation_id,
        action_events=action_events,
        current_user=execution_user,
        credentials=credentials,
        source="state_patch",
        context_already_prepared=True,
    )

    return ArtifactStateUpdateResponse(
        **(await artifact_to_response(artifact)).model_dump(),
        resolved_review_marker_id=(
            review_marker.id if review_marker is not None and review_marker.state == "resolved" else None
        ),
    )


@router.post(
    "/{artifact_id}/call-agent",
    response_model=ArtifactActionResponse,
    response_model_exclude_none=True,
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def call_agent_from_artifact(
    http_request: Request,
    artifact_id: Annotated[str, Path(description="Artifact ID")],
    body: ArtifactComponentCall,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(security)],
) -> ArtifactActionResponse:
    """Use the existing durable action/outbox flow for an authored button call."""
    return await record_artifact_action(
        http_request,
        artifact_id=artifact_id,
        body=ArtifactActionRequest(
            action_name=BUTTON_CLICKED_ACTION,
            event_id=body.event_id,
            summary=body.model_dump(by_alias=True),
        ),
        current_user=current_user,
        credentials=credentials,
    )


@router.post(
    "/{artifact_id}/action",
    response_model=ArtifactActionResponse,
    response_model_exclude_none=True,
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def record_artifact_action(
    http_request: Request,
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

    ``actionName`` must be declared as an event action for the artifact type.
    A saved A2MDX Form declares ``form_submitted`` through its validated source;
    its typed answers and reviewed revision are checked before persistence.
    State actions belong in ``PATCH /state`` so the artifact state
    and replay ledger update atomically. ``summary`` is JSON-serialized into
    the ``<artifact_action>`` body the agent sees on the next turn.
    """
    artifact, db, spec, form_source = await _require_action_target(artifact_id, current_user, body)

    summary = body.summary
    _serialize_action_summary(summary)
    expected_updated_at = None
    action_part_id = artifact_action_part_id(artifact.id, body.action_name, body.event_id)
    if form_source is not None:
        # Accepted client intents remain receipts even after form edits or history rewrites.
        existing = await ConversationPartReadStore(db).get_conversation_part(
            action_part_id, conversation_id=artifact.conversation_id
        )
        if existing is not None:
            return ArtifactActionResponse(
                ok=True,
                part_id=action_part_id,
                triggers_follow_up=True,
                follow_up_part_id=artifact_action_follow_up_part_id(
                    artifact_id=artifact.id, action_name=body.action_name, event_id=body.event_id
                ),
            )
        try:
            if body.action_name == BUTTON_CLICKED_ACTION:
                summary, expected_updated_at = prepare_agent_call(form_source, artifact.content, summary)
            else:
                prepared = prepare_form_submission(form_source, artifact.content, summary)
                summary = prepared.summary
                expected_updated_at = prepared.expected_updated_at
        except ArtifactContentConflict as exc:
            raise ApiError(409, ErrorCode.ARTIFACT_CONTENT_CONFLICT, str(exc)) from exc
        except ValidationError as exc:
            error_detail = {
                "message": "Form response is invalid",
                "errors": exc.errors(include_input=False, include_context=False),
            }
            raise ApiError(
                400,
                ErrorCode.ARTIFACT_FORM_INVALID,
                legacy_detail_message(error_detail),
                error_detail,
                legacy_detail=error_detail,
            ) from exc
        except ValueError as exc:
            raise ApiError(400, ErrorCode.ARTIFACT_FORM_INVALID, str(exc)) from exc
    else:
        summary = _validate_action_summary(
            artifact_type=artifact.artifact_type,
            action_name=body.action_name,
            summary=summary,
        )
    summary_text = _serialize_action_summary(summary)
    triggers_follow_up = form_source is not None or get_event_action_triggers_follow_up(
        artifact.artifact_type, body.action_name
    )
    # Establish all context required by post-commit delivery before recording the
    # idempotent action. A stale/temporarily unavailable selected scope must not
    # leave a committed action whose deterministic replay can never enqueue its
    # follow-up or goal progress.
    execution_user = await get_execution_principal(http_request, current_user)
    await set_request_tool_context(current_user=execution_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(http_request, current_user)
    knowledge_base_scope = get_knowledge_base_scope()
    model_policy_overlay = runtime_model_policy_overlay(execution_user)
    follow_up_part_id = None
    outbox_intent = None
    if triggers_follow_up:
        if execution_user.runtime_budget_context is None:
            raise ApiError(
                503, ErrorCode.ARTIFACT_BUDGET_UNAVAILABLE, "Budget context is unavailable for artifact follow-up."
            )
        follow_up_part_id = artifact_action_follow_up_part_id(
            artifact_id=artifact.id, action_name=body.action_name, event_id=body.event_id
        )
        follow_up_payload: dict[str, Any] = {
            "conversation_id": artifact.conversation_id,
            "user_id": execution_user.user_id,
            "artifact_id": artifact.id,
            "artifact_type": artifact.artifact_type,
            "label": spec.label,
            "action_name": body.action_name,
            "event_id": body.event_id,
            ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY: action_part_id,
            "summary": summary,
            "seed_part_id": follow_up_part_id,
        }
        if knowledge_base_scope is not None:
            follow_up_payload[KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY] = knowledge_base_scope.to_payload()
        follow_up_payload["model_policy_overlay"] = (
            model_policy_overlay.to_payload() if model_policy_overlay is not None else None
        )
        runtime_scope_snapshot = RuntimeScopeSnapshot.capture(execution_user)
        follow_up_payload["runtime_scope_snapshot"] = (
            runtime_scope_snapshot.to_payload() if runtime_scope_snapshot is not None else None
        )
        follow_up_payload["budget_context"] = execution_user.runtime_budget_context.model_dump(
            mode="json", by_alias=True
        )
        outbox_intent = (HANDLER_ARTIFACT_ACTION_FOLLOW_UP, follow_up_payload)
    try:
        part_id, is_new_action = await write_artifact_action_part(
            conversation_id=artifact.conversation_id,
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            label=spec.label,
            action_name=body.action_name,
            timestamp=body.at,
            summary=summary_text,
            event_limit=_MAX_ACTION_EVENTS_PER_ARTIFACT_ACTION,
            review_marker_projection=artifact_review_marker_projection(spec),
            unique_suffix=body.event_id,
            expected_updated_at=expected_updated_at,
            outbox_intent=outbox_intent,
        )
    except (ArtifactActionEventLimitError, ArtifactContentConflict, ArtifactCatalogChangedError) as exc:
        raise ApiError(409, ErrorCode.ARTIFACT_ACTION_CONFLICT, str(exc)) from exc
    if not is_new_action:
        return ArtifactActionResponse(
            ok=True,
            part_id=part_id,
            triggers_follow_up=triggers_follow_up,
            follow_up_part_id=follow_up_part_id,
        )

    if not triggers_follow_up:
        await _try_queue_goal_progress_after_artifact_action(
            conversation_id=artifact.conversation_id,
            user_id=current_user.user_id,
            artifact_action_part_id=part_id,
            source="event_action",
            knowledge_base_scope=knowledge_base_scope,
            model_policy_overlay=model_policy_overlay,
            budget_context=current_user.runtime_budget_context,
        )
    return ArtifactActionResponse(
        ok=True,
        part_id=part_id,
        triggers_follow_up=triggers_follow_up,
        follow_up_part_id=follow_up_part_id,
    )


async def _require_action_target(artifact_id: str, current_user: AuthenticatedPrincipal, body: ArtifactActionRequest):
    artifact = await require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    db = await get_database()
    spec = await lookup_artifact(
        db,
        artifact.artifact_type,
        include_unavailable=True,
        include_archived=True,
    )
    if not spec:
        raise ApiError(
            500,
            ErrorCode.ARTIFACT_TYPE_UNREGISTERED,
            f"Artifact type '{artifact.artifact_type}' is not registered in this tenant.",
        )
    declared_events = get_event_actions(artifact.artifact_type)
    form_source = spec.mdx_source if body.action_name in {FORM_SUBMITTED_ACTION, BUTTON_CLICKED_ACTION} else None
    if form_source is None and body.action_name not in declared_events:
        declared = ", ".join(sorted(declared_events)) or "(none)"
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_ACTION_UNDECLARED,
            f"Event action '{body.action_name}' is not declared on artifact type "
            f"'{artifact.artifact_type}'. Declared event actions: {declared}",
        )
    return artifact, db, spec, form_source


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
        raise ApiError(400, ErrorCode.PLAN_OPERATION_INVALID, str(exc)) from exc
    except PlanStepNotFoundError as exc:
        raise ApiError(409, ErrorCode.PLAN_STEP_MISSING, str(exc)) from exc
    except OptimisticLockError as exc:
        raise ApiError(409, ErrorCode.PLAN_REVISION_CONFLICT, str(exc)) from exc
    if not updated:
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

    return await artifact_to_response(updated)


@router.patch("/{artifact_id}/content", response_model=ArtifactResponse, dependencies=[authorize(RESOURCE_ACCESS)])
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
            expected_updated_at=body.expected_updated_at,
        )
    except ArtifactContentPermissionError as exc:
        error_detail = {
            "message": str(exc),
            "forbidden_keys": exc.forbidden_keys,
        }
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_CONTENT_FORBIDDEN,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except ArtifactContentValidationError as exc:
        error_detail = {
            "message": str(exc),
            "errors": exc.errors,
        }
        raise ApiError(
            400,
            ErrorCode.ARTIFACT_CONTENT_INVALID,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except OptimisticLockError as exc:
        raise ApiError(409, ErrorCode.ARTIFACT_CONTENT_CONFLICT, str(exc)) from exc
    except ArtifactCatalogChangedError as exc:
        raise ApiError(
            409, ErrorCode.ARTIFACT_TYPE_CHANGED, "This artifact type changed. Reload it before editing."
        ) from exc
    if not updated:
        raise ApiError(404, ErrorCode.ARTIFACT_NOT_FOUND, f"Artifact {artifact_id} not found")

    return await artifact_to_response(updated)


@router.get(
    "/{artifact_id}/download",
    response_class=Response,
    responses=download_responses(
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "text/csv",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ),
)
async def download_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    output_format: Annotated[
        Literal["docx", "pdf", "xlsx", "csv"], Query(alias="format", description="Export format")
    ] = "docx",
    sheet_name: Annotated[str | None, Query(description="Exact worksheet name for CSV export", min_length=1)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> Response:
    artifact = await require_artifact(artifact_id)

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
    )

    content = artifact.content if isinstance(artifact.content, dict) else {}
    if sheet_name is not None and output_format != "csv":
        raise ApiError(
            400, ErrorCode.EXPORT_SHEET_UNSUPPORTED, "sheet_name is only supported for spreadsheet CSV exports"
        )
    if output_format in {"xlsx", "csv"}:
        if artifact.artifact_type != "spreadsheet":
            raise ApiError(
                400, ErrorCode.SPREADSHEET_REQUIRED, f"{output_format.upper()} export requires a spreadsheet artifact"
            )
        try:
            export_bytes = (
                workbook_csv(content, sheet_name=sheet_name) if output_format == "csv" else workbook_xlsx(content)
            )
        except ValidationError as exc:
            raise ApiError(
                400, ErrorCode.SPREADSHEET_SNAPSHOT_INVALID, "Spreadsheet has no valid calculated snapshot"
            ) from exc
        except ValueError as exc:
            detail = str(exc) if output_format == "csv" else "Spreadsheet has no valid calculated snapshot"
            raise ApiError(400, ErrorCode.SPREADSHEET_EXPORT_INVALID, detail) from exc
        return Response(
            content=export_bytes,
            media_type=CSV_CONTENT_TYPE if output_format == "csv" else XLSX_CONTENT_TYPE,
            headers={"Content-Disposition": f'attachment; filename="workbook.{output_format}"'},
        )

    markdown = content.get("content")
    title = str(content.get("title") or "Report")

    if not isinstance(markdown, str) or not markdown:
        raise ApiError(400, ErrorCode.MARKDOWN_MISSING, "Artifact has no markdown content to export")

    safe_filename = "".join(c if c.isalnum() or c in " -_" else "_" for c in title).strip() or "Report"
    try:
        if output_format == "docx":
            export_bytes = await markdown_to_docx(
                markdown,
                title=title,
                tenant=current_user.tenant_name,
                conversation_id=artifact.conversation_id,
            )
            media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        else:
            export_bytes = await markdown_to_pdf(
                markdown,
                title=title,
                tenant=current_user.tenant_name,
                conversation_id=artifact.conversation_id,
            )
            media_type = "application/pdf"
    except Exception as e:  # noqa: BLE001 - convert arbitrary converter failures to the correlated HTTP error boundary
        logger.error(
            "Failed to convert artifact",
            event="artifact.download.convert_failed",
            data={"artifact_id": artifact_id, "output_format": output_format, **exception_log_data(e)},
            exc_info=True,
        )
        raise ApiError(
            500, ErrorCode.ARTIFACT_CONVERSION_FAILED, f"Failed to convert artifact to {output_format.upper()}"
        ) from e

    return Response(
        content=export_bytes,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}.{output_format}"'},
    )


register_artifact_action_routes(router)
