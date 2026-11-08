"""
Artifact Endpoints for managing interactive UI component artifacts.
"""

import json
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from app.endpoints._artifact_action_helpers import (
    queue_goal_progress_for_artifact_state_actions as _queue_goal_progress_for_artifact_state_actions,
    try_queue_goal_progress_after_artifact_action as _try_queue_goal_progress_after_artifact_action,
)
from app.endpoints._artifact_response import (
    ArtifactResponse,
    artifact_to_response as _artifact_to_response,
    artifacts_to_responses,
)
from app.endpoints.artifact_action_routes import register_artifact_action_routes
from app.endpoints.execution_principal import bind_selected_scope_partition, get_execution_principal
from app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.request_context import (
    set_request_tool_context as _set_request_tool_context,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from framework.artifacts import Artifact, get_artifact as _lookup_artifact, list_artifacts as _list_artifacts
from framework.artifacts.action_metadata import resolve_artifact_action_surface
from framework.artifacts.context_writer import artifact_action_part_id, write_artifact_action_part
from framework.artifacts.custom_forms import FORM_SUBMITTED_ACTION, prepare_form_submission
from framework.artifacts.custom_requests import BUTTON_CLICKED_ACTION, ArtifactComponentCall, prepare_agent_call
from framework.artifacts.defaults import get_artifact_runtime_config
from framework.artifacts.follow_up import (
    ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY,
    KNOWLEDGE_BASE_SCOPE_PAYLOAD_KEY,
    artifact_action_follow_up_part_id,
)
from framework.artifacts.specs import (
    ArtifactContentValidationError,
    ArtifactStateValidationError,
    get_event_action_triggers_follow_up,
    get_event_actions,
    get_event_schema,
)
from framework.context.tool_context import get_knowledge_base_scope
from framework.database.base import ArtifactCatalogChangedError, ArtifactContentConflict, ArtifactData
from framework.database.connection import get_database
from framework.exceptions import ArtifactActionEventLimitError, OptimisticLockError, ToolError
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.execution.scoped_runtime import runtime_model_policy_overlay
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_review_markers import artifact_review_marker_projection
from framework.services.artifact_service import (
    ARTIFACT_WRITE_ACCESS_LEVEL,
    ArtifactContentPermissionError,
    ArtifactService,
    ArtifactStatePermissionError,
)
from framework.services.conversation_service import ConversationService
from framework.services.outbox_handlers import (
    HANDLER_ARTIFACT_ACTION_FOLLOW_UP,
)
from tools.internal.plan_update import (
    MAX_PLAN_UPDATES,
    PlanStepNotFoundError,
    UserPlanOpError,
    UserStepUpdate,
)

logger = get_logger()


def _renderable_artifact_specs(specs: list[Artifact]) -> list[Artifact]:
    """Choose one definition per type name for persisted artifact rendering.

    Runtime artifact instances store the type name, so a reused name must map
    to one spec. Prefer its active definition, falling back to the most recently
    updated archived definition when no active row exists.
    """
    by_name: dict[str, Artifact] = {}
    for spec in specs:
        current = by_name.get(spec.name)
        spec_priority = (spec.is_active, spec.updated_at.isoformat() if spec.updated_at else "", spec.id)
        current_priority = (
            (
                current.is_active,
                current.updated_at.isoformat() if current.updated_at else "",
                current.id,
            )
            if current
            else None
        )
        if current_priority is None or spec_priority > current_priority:
            by_name[spec.name] = spec
    return sorted(by_name.values(), key=lambda spec: spec.name)


async def _require_artifact(artifact_id: str) -> ArtifactData:
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    return artifact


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


def _tool_error_message(exc: ToolError) -> str:
    raw = getattr(exc, "message", None) or str(exc)
    return redact_text(raw, max_chars=500)


class ArtifactListResponse(BaseModel):
    artifacts: list[ArtifactResponse]
    total: int
    limit: int
    offset: int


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
        artifacts=await artifacts_to_responses(artifacts),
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
    specs = await _list_artifacts(db=db, include_unavailable=True, include_archived=True)
    for spec in _renderable_artifact_specs(specs):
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
                "renderSpec": spec.render_spec,
                "exampleContent": spec.example_content,
                "mdxSource": spec.mdx_source,
                "exampleData": spec.example_data,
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

    return await _artifact_to_response(artifact)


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


@router.patch("/{artifact_id}/state", response_model=ArtifactStateUpdateResponse)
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
        raise HTTPException(
            status_code=413,
            detail=f"Artifact state update cannot exceed {_MAX_ARTIFACT_STATE_UPDATE_BYTES} bytes",
        )

    # Resolve every dependency needed by the post-commit goal wake before the
    # atomic state/action-event write. Otherwise a transient scope-provider
    # failure can strand a deterministic action event that a retry will not
    # recreate.
    execution_user = await get_execution_principal(http_request, current_user)
    await _set_request_tool_context(current_user=execution_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(http_request, current_user)
    try:
        state_result = await ArtifactService.update_artifact_state_for_user_with_action_events(
            artifact_id=artifact_id,
            state=body.state,
            user_id=execution_user.user_id,
        )
        artifact, action_events, review_marker = state_result
    except ArtifactContentConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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
        current_user=execution_user,
        credentials=credentials,
        source="state_patch",
        context_already_prepared=True,
    )

    return ArtifactStateUpdateResponse(
        **(await _artifact_to_response(artifact)).model_dump(),
        resolved_review_marker_id=(
            review_marker.id if review_marker is not None and review_marker.state == "resolved" else None
        ),
    )


@router.post("/{artifact_id}/call-agent", response_model=ArtifactActionResponse, response_model_exclude_none=True)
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


@router.post("/{artifact_id}/action", response_model=ArtifactActionResponse, response_model_exclude_none=True)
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
    artifact = await _require_artifact(artifact_id)
    if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )

    db = await get_database()
    spec = await _lookup_artifact(
        db,
        artifact.artifact_type,
        include_unavailable=True,
        include_archived=True,
    )
    if not spec:
        raise HTTPException(
            status_code=500,
            detail=f"Artifact type '{artifact.artifact_type}' is not registered in this tenant.",
        )
    declared_events = get_event_actions(artifact.artifact_type)
    form_source = spec.mdx_source if body.action_name in {FORM_SUBMITTED_ACTION, BUTTON_CLICKED_ACTION} else None
    if form_source is None and body.action_name not in declared_events:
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
    expected_updated_at = None
    action_part_id = artifact_action_part_id(artifact.id, body.action_name, body.event_id)
    if form_source is not None:
        # Accepted client intents remain receipts even after form edits or history rewrites.
        existing = await db.get_conversation_part(action_part_id, conversation_id=artifact.conversation_id)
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
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValidationError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Form response is invalid",
                    "errors": exc.errors(include_input=False, include_context=False),
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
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
    await _set_request_tool_context(current_user=execution_user, credentials=credentials)
    await bind_knowledge_base_scope_authority(http_request, current_user)
    knowledge_base_scope = get_knowledge_base_scope()
    model_policy_overlay = runtime_model_policy_overlay(execution_user)
    follow_up_part_id = None
    outbox_intent = None
    if triggers_follow_up:
        if execution_user.runtime_budget_context is None:
            raise HTTPException(status_code=503, detail="Budget context is unavailable for artifact follow-up.")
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
        raise HTTPException(status_code=409, detail=str(exc)) from exc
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

    return await _artifact_to_response(updated)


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
            expected_updated_at=body.expected_updated_at,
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
    except ArtifactCatalogChangedError as exc:
        raise HTTPException(status_code=409, detail="This artifact type changed. Reload it before editing.") from exc
    if not updated:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")

    return await _artifact_to_response(updated)


@router.get("/{artifact_id}/download")
async def download_artifact(
    artifact_id: str = Path(..., description="Artifact ID"),
    output_format: Annotated[
        Literal["docx", "pdf", "xlsx", "csv"], Query(alias="format", description="Export format")
    ] = "docx",
    sheet_name: Annotated[str | None, Query(description="Exact worksheet name for CSV export", min_length=1)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> Response:
    artifact = await _require_artifact(artifact_id)

    await require_conversation_access(
        artifact.conversation_id,
        current_user.user_id,
    )

    content = artifact.content if isinstance(artifact.content, dict) else {}
    if sheet_name is not None and output_format != "csv":
        raise HTTPException(status_code=400, detail="sheet_name is only supported for spreadsheet CSV exports")
    if output_format in {"xlsx", "csv"}:
        from framework.spreadsheets.export import CSV_CONTENT_TYPE, XLSX_CONTENT_TYPE, workbook_csv, workbook_xlsx

        if artifact.artifact_type != "spreadsheet":
            raise HTTPException(
                status_code=400, detail=f"{output_format.upper()} export requires a spreadsheet artifact"
            )
        try:
            export_bytes = (
                workbook_csv(content, sheet_name=sheet_name) if output_format == "csv" else workbook_xlsx(content)
            )
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail="Spreadsheet has no valid calculated snapshot") from exc
        except ValueError as exc:
            detail = str(exc) if output_format == "csv" else "Spreadsheet has no valid calculated snapshot"
            raise HTTPException(status_code=400, detail=detail) from exc
        return Response(
            content=export_bytes,
            media_type=CSV_CONTENT_TYPE if output_format == "csv" else XLSX_CONTENT_TYPE,
            headers={"Content-Disposition": f'attachment; filename="workbook.{output_format}"'},
        )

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
    scope: Annotated[Literal["visible", "tenant"], Query()] = "visible",
) -> list[ArtifactResponse]:
    """Get all artifacts for a conversation.

    Returns artifacts ordered by creation time.
    """
    if scope == "tenant":
        await require_tenant_admin_principal(current_user, detail="Tenant admin permission required")
        if await ConversationService.get_conversation(conversation_id) is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        await require_conversation_access(conversation_id, current_user.user_id)
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    artifacts = [
        artifact for artifact in artifacts if not ArtifactService.is_internal_artifact_type(artifact.artifact_type)
    ]

    return await artifacts_to_responses(artifacts)


register_artifact_action_routes(router)
