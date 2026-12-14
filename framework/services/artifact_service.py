"""
Artifact service for managing interactive UI component artifacts.

Artifacts are first-class, backend-managed entities representing interactive
UI components (email drafts, meeting schedulers, etc.) with structured content
and user interaction state.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Sequence, TypedDict, overload
import uuid

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, TimeoutError as SQLAlchemyTimeoutError

from framework.artifacts import Artifact, derive_status, get_artifact, plans
from framework.artifacts.assets import validate_a2mdx_assets
from framework.artifacts.catalog import get_artifact_labels
from framework.artifacts.child_drafts import (
    ArtifactAuthoringScope,
    artifact_authoring_scope,
    current_artifact_authoring_scope,
)
from framework.artifacts.context_writer import (
    artifact_id_hint,
    build_artifact_action_event_payload,
    build_artifact_summary_event_payload,
)
from framework.artifacts.custom_renderer import (
    CUSTOM_ARTIFACT_DRAFT_TYPE,
    a2mdx_asset_references,
    a2mdx_map_artifact_references,
    is_generated_custom_artifact_type,
    validate_custom_artifact_runtime_data,
)
from framework.artifacts.defaults import (
    ArtifactAfterCreate,
    artifact_server_managed_content_keys,
    artifact_server_managed_state_keys,
    get_artifact_default,
    is_llm_authored_artifact_type,
)
from framework.artifacts.html_charts import HTML_CHART_RENDERER_VERSION, html_chart_source_hash
from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from framework.artifacts.json_contract import json_values_equal
from framework.artifacts.plans import PLAN_ARTIFACT_TYPE
from framework.artifacts.progress import terminal_artifact_state
from framework.artifacts.specs import (
    ArtifactContentValidationError,
    ArtifactStateValidationError,
    artifact_tool_action_config_for_completed_state,
    artifact_tool_action_configs_for_type,
    artifact_tool_action_managed_state_keys,
    get_content_edit_action,
    get_content_schema,
    normalize_artifact_content,
    normalize_artifact_state,
)
from framework.artifacts.summarizers import artifact_title, get_summarizer
from framework.database.approval_artifact_store import list_pending_approval_artifacts
from framework.database.artifact_read_store import ArtifactReadStore
from framework.database.base import (
    ApprovalArtifactPersistenceProjection,
    ArtifactCatalogChangedError,
    ArtifactContentConflict,
    ArtifactData,
    ArtifactDraftData,
    ArtifactPersistenceProjection,
    ArtifactStateSystemEventBuilder,
    ConversationMarkerData,
    InternalArtifactPersistenceProjection,
    PendingApprovalPosition,
)
from framework.database.connection import get_database, tenant_session_scope
from framework.database.conversation_grant_store import ConversationGrantStore
from framework.database.conversation_marker_store import ConversationMarkerStore
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import (
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStatus,
    ApprovalTimelineState,
    PendingApprovalPage,
    parse_approval_datetime,
    validate_approval_timeout_seconds,
)
from framework.services.artifact_review_markers import artifact_review_marker_projection, build_review_marker_projection
from framework.services.artifact_store import ArtifactStore
from framework.utils.async_tasks import fire_and_forget
from framework.utils.datetime_utils import iso_or_none
from framework.utils.json_types import JsonObject
from framework.utils.validation import is_exact_str

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = get_logger()

APPROVAL_ARTIFACT_TYPE = "approval_request"
INTERNAL_ARTIFACT_TYPES = frozenset({APPROVAL_ARTIFACT_TYPE})
_APPROVAL_REQUEST_CONTENT_FIELDS = frozenset(
    {
        "tool_id",
        "tool_name",
        "arguments",
        "description",
        "user_id",
        "agent_name",
        "call_id",
        "timestamp",
        "timeout_seconds",
        "expires_at",
    }
)


def _approval_artifact_exact_string(value: Any, field_name: str) -> str:
    if type(value) is not str or not is_exact_str(value):
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    return value


def _approval_artifact_optional_string(value: Any, field_name: str) -> str | None:
    if value is not None and type(value) is not str:
        raise TypeError(f"{field_name} must be a string or null")
    return value


@overload
def _approval_artifact_datetime(value: Any, field_name: str, *, optional: Literal[False]) -> datetime: ...
@overload
def _approval_artifact_datetime(value: Any, field_name: str, *, optional: bool) -> datetime | None: ...
def _approval_artifact_datetime(value: Any, field_name: str, *, optional: bool) -> datetime | None:
    if value is None:
        if optional:
            return None
        raise ValueError(f"{field_name} is required")
    if type(value) is not str:
        raise TypeError(f"{field_name} must be an ISO-8601 string")
    return parse_approval_datetime(value)


class PresentedArtifactDescriptor(TypedDict):
    """One artifact an agent response presents to the user."""

    artifact_id: str
    artifact_type: str
    title: NotRequired[str]


class ArtifactPresentationContractError(Exception):
    """Raised when a presented marker cannot resolve to a user artifact."""


# Prefix the streaming pipeline stamps onto an artifact's ``created_by_part_id`` /
# ``updated_by_part_id`` so the producing agent turn (its ``call_id``) is
# recoverable. Run-scoping reverses it to tie artifacts back to a run's calls.
_ARTIFACT_CREATOR_PART_PREFIX = "msg_asst_"
ARTIFACT_WRITE_ACCESS_LEVEL = "editor"
_MAX_ARTIFACT_REPLAY_SUMMARY_BYTES = 8 * 1024
_SERVER_MANAGED_STATE_KEYS = frozenset(
    {
        "failure_reason",
        "progress_phase",
        "status_label",
        "stream_status",
    }
)


class ArtifactStatePermissionError(ValueError):
    """Raised when a user tries to write state keys owned by backend actions."""

    def __init__(self, artifact_type: str, forbidden_keys: list[str]) -> None:
        self.artifact_type = artifact_type
        self.forbidden_keys = forbidden_keys
        keys = ", ".join(forbidden_keys)
        super().__init__(f"State keys are server-managed for artifact type '{artifact_type}': {keys}.")


class ArtifactContentPermissionError(ValueError):
    """Raised when a user tries to write content keys owned by backend actions."""

    def __init__(self, artifact_type: str, forbidden_keys: list[str]) -> None:
        self.artifact_type = artifact_type
        self.forbidden_keys = forbidden_keys
        keys = ", ".join(forbidden_keys)
        super().__init__(f"Content keys are server-managed for artifact type '{artifact_type}': {keys}.")


class ArtifactContentLockedError(ArtifactContentPermissionError):
    """Raised when a write would change the content of an artifact whose review a user action resolved."""

    def __init__(self, artifact_type: str, resolved_action: str, forbidden_keys: list[str]) -> None:
        super().__init__(artifact_type, forbidden_keys)
        self.resolved_action = resolved_action
        self.args = (
            f"This {artifact_type} artifact is already {resolved_action}, so its content can no longer change. "
            "Create a new artifact for a different version.",
        )


def _reject_server_managed_user_state(artifact_type: str, state: dict[str, Any]) -> None:
    managed_keys = (
        _SERVER_MANAGED_STATE_KEYS
        | artifact_server_managed_state_keys(artifact_type)
        | artifact_tool_action_managed_state_keys(artifact_type)
    )
    forbidden = sorted(managed_keys.intersection(state))
    if forbidden:
        raise ArtifactStatePermissionError(artifact_type, forbidden)


def _preserve_server_managed_content(
    artifact_type: str,
    current_content: dict[str, Any],
    next_content: dict[str, Any],
    current_state: dict[str, Any],
) -> dict[str, Any]:
    content_locked = any(
        current_state.get(state_key) is True
        for config in artifact_tool_action_configs_for_type(artifact_type)
        for state_key in (
            config.completed_state,
            config.in_progress_state,
            config.outcome_unknown_state,
            config.discarded_state,
        )
        if state_key is not None
    )
    default = get_artifact_default(artifact_type)
    resolved_action = next(
        (
            action
            for action in (default.review_resolves_on if default is not None and default.requires_review else ())
            if current_state.get(action) is True
        ),
        None,
    )
    if (content_locked or resolved_action is not None) and not json_values_equal(next_content, current_content):
        changed_keys = sorted(
            key
            for key in set(current_content) | set(next_content)
            if key not in current_content
            or key not in next_content
            or not json_values_equal(current_content[key], next_content[key])
        )
        if resolved_action is not None:
            raise ArtifactContentLockedError(artifact_type, resolved_action, changed_keys)
        raise ArtifactContentPermissionError(artifact_type, changed_keys)

    managed_keys = artifact_server_managed_content_keys(artifact_type)
    if not managed_keys:
        return next_content

    incoming_managed = sorted(managed_keys.intersection(next_content))
    changed = [
        key
        for key in incoming_managed
        if key not in current_content or not json_values_equal(next_content[key], current_content[key])
    ]
    if changed:
        raise ArtifactContentPermissionError(artifact_type, changed)

    preserved = {key: current_content[key] for key in managed_keys if key in current_content}
    return {**next_content, **preserved}


def _normalize_content_for_persistence(
    artifact_type: str, content: dict[str, Any], *, previous: dict[str, Any] | None
) -> dict[str, Any]:
    normalized = normalize_artifact_content(artifact_type, content, previous=previous)
    if artifact_type in {"html_canvas", "magazine"}:
        try:
            result = validate_html_canvas_document(normalized.get("html"))
        except HtmlValidationError as exc:
            raise ArtifactContentValidationError(
                artifact_type,
                [{"loc": ("html",), "msg": str(exc), "type": "value_error.html_safety"}],
            ) from exc
        normalized["html"] = result.html
    elif artifact_type == "motion_html_canvas":
        try:
            result = validate_html_canvas_document(normalized.get("html"), require_motion=True)
        except HtmlValidationError as exc:
            raise ArtifactContentValidationError(
                artifact_type,
                [{"loc": ("html",), "msg": str(exc), "type": "value_error.html_safety"}],
            ) from exc
        normalized["html"] = result.html
        normalized["duration_seconds"] = result.duration_seconds
        normalized["frame_count"] = result.frame_count
    return normalized


async def _validate_a2mdx_assets_for_content(
    db: Any,
    artifact_type: str,
    content: dict[str, Any],
    *,
    conversation_id: str,
    mdx_source: str | None = None,
    session: "AsyncSession | None" = None,
) -> None:
    if artifact_type == CUSTOM_ARTIFACT_DRAFT_TYPE:
        source = content["mdx"]["source"]
        data = content["example_data"]
        owner = None  # Reusable examples are not runtime attachments of the authoring chat.
        prefix = "example_data"
    elif mdx_source is not None:
        source, data, owner, prefix = mdx_source, content, conversation_id, "content"
    else:
        return
    map_ids = a2mdx_map_artifact_references(source, data)
    if map_ids:
        maps = await ArtifactReadStore(db).get_artifacts_by_ids(conversation_id, sorted(map_ids))
        if {str(item.id) for item in maps if item.artifact_type == "map"} != map_ids:
            raise ArtifactContentValidationError(
                artifact_type,
                [
                    {
                        "loc": (prefix,),
                        "msg": "Map.artifact_id must reference a saved map in this conversation.",
                        "type": "value_error.map_artifact_unavailable",
                    }
                ],
            )
    references = a2mdx_asset_references(source, data)
    if references:
        async with tenant_session_scope(session) as read_session:
            await validate_a2mdx_assets(
                read_session, references, artifact_type=artifact_type, conversation_id=owner, path_prefix=prefix
            )


async def _prepare_owned_content(
    artifact_type: str, content: dict[str, Any], *, previous: dict[str, Any] | None
) -> dict[str, Any]:
    normalized = _normalize_content_for_persistence(artifact_type, content, previous=previous)
    default = get_artifact_default(artifact_type)
    if default is not None and default.content_preparer is not None:
        try:
            prepared = await default.content_preparer(
                {key: value for key, value in normalized.items() if key not in default.derived_content_keys}
            )
        except ValueError as exc:
            raise ArtifactContentValidationError(
                artifact_type, [{"loc": (), "msg": str(exc), "type": "value_error.content_preparation"}]
            ) from exc
        prepared.update(
            {key: normalized[key] for key in artifact_server_managed_content_keys(artifact_type) if key in normalized}
        )
        return _normalize_content_for_persistence(artifact_type, prepared, previous=previous)
    return normalized


async def _validate_content_for_persistence(
    db: Any,
    artifact_type: str,
    content: dict[str, Any],
    *,
    conversation_id: str,
    previous: dict[str, Any] | None,
) -> dict[str, Any]:
    if get_content_schema(artifact_type) is not None or get_artifact_default(artifact_type) is not None:
        normalized = await _prepare_owned_content(artifact_type, content, previous=previous)
        await _validate_a2mdx_assets_for_content(db, artifact_type, normalized, conversation_id=conversation_id)
        return normalized
    spec = await get_artifact(
        db,
        artifact_type,
        include_unavailable=True,
        include_archived=True,
    )
    if spec is None:
        return content
    normalized = _validate_custom_content(spec, content)
    await _validate_a2mdx_assets_for_content(
        db, artifact_type, normalized, conversation_id=conversation_id, mdx_source=spec.mdx_source
    )
    return normalized


def _validate_custom_content(spec: Artifact, content: dict[str, Any]) -> dict[str, Any]:
    try:
        if spec.mdx_source is not None and spec.example_data is not None:
            validate_custom_artifact_runtime_data(spec.example_data, content, mdx_source=spec.mdx_source)
    except ValueError as exc:
        raise ArtifactContentValidationError(
            spec.name,
            [
                {
                    "loc": ("content",),
                    "msg": str(exc),
                    "type": "value_error.custom_artifact",
                    "input": content,
                }
            ],
        ) from exc
    return content


async def _load_artifact_context_spec(db: Any, name: str) -> tuple[Any | None, Any | None]:
    spec = await get_artifact(
        db,
        name,
        include_unavailable=True,
        include_archived=True,
    )
    if not spec:
        return None, None
    return spec, get_summarizer(spec.summarizer_name)


def _build_artifact_summary_events_from_spec(
    spec: Any | None,
    summarizer: Any | None,
    artifact: ArtifactData,
    content: dict[str, Any],
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    if spec is None or summarizer is None:
        return []
    summary_dict = summarizer(content)
    if not summary_dict:
        return []

    summary = f"{artifact_id_hint(artifact.id)}\n{_serialize_replay_summary(summary_dict)}"
    return [
        build_artifact_summary_event_payload(
            artifact_id=artifact.id,
            artifact_type=artifact.artifact_type,
            label=spec.label,
            status=derive_status(spec, state),
            summary=summary,
        )
    ]


async def _build_artifact_summary_events(
    db: Any,
    artifact: ArtifactData,
    content: dict[str, Any],
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    spec, summarizer = await _load_artifact_context_spec(db, artifact.artifact_type)
    return _build_artifact_summary_events_from_spec(spec, summarizer, artifact, content, state)


def _build_artifact_action_events_from_spec(
    spec: Any | None,
    summarizer: Any | None,
    artifact: ArtifactData,
    old_state: dict[str, Any],
    new_state: dict[str, Any],
) -> list[dict[str, Any]]:
    if spec is None or summarizer is None or not spec.actions:
        return []
    events: list[dict[str, Any]] = []
    for action_name, timestamp_key in spec.actions.items():
        new_value = new_state.get(action_name)
        old_value = old_state.get(action_name)
        new_flag = _state_action_flag(artifact.artifact_type, action_name, new_value)
        old_flag = _state_action_flag(artifact.artifact_type, action_name, old_value)
        if new_flag == old_flag:
            continue

        content_dict = artifact.content if isinstance(artifact.content, dict) else {}
        summary_dict = summarizer(content_dict)
        timestamp = new_state.get(timestamp_key) if timestamp_key else None
        if summary_dict and isinstance(summary_dict, dict):
            summary_dict = dict(summary_dict)
            summary_dict["action"] = action_name
            summary_dict["value"] = new_flag
            if timestamp:
                summary_dict["at"] = str(timestamp)
            tool_action = artifact_tool_action_config_for_completed_state(
                artifact.artifact_type,
                action_name,
            )
            if new_flag and tool_action is not None:
                summary_dict["tool_name"] = new_state.get(tool_action.tool_name_state)
                summary_dict["approval_source"] = new_state.get(tool_action.approval_source_state)
                summary_dict["content_hash"] = new_state.get(tool_action.content_hash_state)
        summary = _serialize_replay_summary(summary_dict) if summary_dict else spec.label
        events.append(
            build_artifact_action_event_payload(
                artifact_id=artifact.id,
                artifact_type=artifact.artifact_type,
                label=spec.label,
                action_name=action_name,
                timestamp=str(timestamp) if timestamp else None,
                summary=summary,
            )
        )
    return events


def _build_user_content_edit_event(
    spec: Any | None,
    artifact: ArtifactData,
    previous_content: dict[str, Any],
) -> dict[str, Any] | None:
    if spec is None:
        return None
    edit_action = get_content_edit_action(artifact.artifact_type)
    if edit_action is None:
        return None
    updated_content = artifact.content if isinstance(artifact.content, dict) else {}
    delta = edit_action.summarizer(previous_content, updated_content)
    if delta is None:
        return None
    return build_artifact_action_event_payload(
        artifact_id=artifact.id,
        artifact_type=artifact.artifact_type,
        label=spec.label,
        action_name=edit_action.action_name,
        timestamp=iso_or_none(datetime.now(timezone.utc), assume_utc=True),
        summary=delta,
        unique_suffix=uuid.uuid4().hex[:12],
    )


def _serialize_replay_summary(summary_dict: dict[str, Any]) -> str:
    replay = summary_dict
    if "preview" in summary_dict:
        facts = dict(summary_dict)
        preview = facts.pop("preview")
        replay = {"summary": facts, "preview": preview}
    summary = json.dumps(replay, ensure_ascii=False, default=str)
    if len(summary.encode("utf-8")) <= _MAX_ARTIFACT_REPLAY_SUMMARY_BYTES:
        return summary
    return json.dumps(
        {
            "title": str(summary_dict.get("title") or "Artifact summary"),
            "summary_omitted": "artifact summary exceeded replay size limit",
        },
        ensure_ascii=False,
    )


def _state_action_flag(name: str, action_name: str, value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ArtifactStateValidationError(
        name,
        [
            {
                "loc": (action_name,),
                "msg": "State action values must be booleans",
                "type": "bool_type",
            }
        ],
    )


def _build_artifact_action_event_builder(spec: Any | None, summarizer: Any | None):
    async def _build_locked_action_events(
        artifact: ArtifactData,
        previous_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        new_state = artifact.state if isinstance(artifact.state, dict) else {}
        return _build_artifact_action_events_from_spec(spec, summarizer, artifact, previous_state, new_state)

    return _build_locked_action_events


async def _run_after_create(after_create: ArtifactAfterCreate, artifact: ArtifactData) -> None:
    # The work outlives the authoring execution, so its writes target the saved row, not a draft revision.
    with artifact_authoring_scope(None):
        await after_create(artifact)


def _new_artifact_id() -> str:
    return f"art_{uuid.uuid4().hex[:12]}"


def _new_artifact_data(
    *,
    conversation_id: str,
    artifact_type: str,
    content: dict[str, Any],
    created_by_part_id: str,
    artifact_id: str | None,
    state: dict[str, Any],
    draft: ArtifactDraftData | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id or _new_artifact_id(),
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=content,
        state=state,
        created_by_part_id=created_by_part_id,
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
        draft=draft,
    )


class ArtifactDraftConflictError(ArtifactPresentationContractError):
    """A child draft cannot be presented without overwriting a newer published version."""


def _draft_write_scope(conversation_id: str) -> ArtifactAuthoringScope | None:
    scope = current_artifact_authoring_scope()
    if scope is None or not scope.writes_drafts:
        return None
    if scope.conversation_id != conversation_id:
        raise ValueError(
            f"Execution {scope.agent_call_id!r} cannot write artifacts in conversation {conversation_id!r}"
        )
    return scope


async def _draft_publisher_call_id(
    scope: ArtifactAuthoringScope, *, session: "AsyncSession | None" = None
) -> str | None:
    if not scope.delegated:
        return None
    async with tenant_session_scope(session) as read_session:
        request = (
            await read_session.execute(
                sa.text(
                    "SELECT parent_call_id, root_call_id FROM conversation_parts "
                    "WHERE conversation_id = :conversation_id AND call_id = :call_id "
                    "AND part_type = 'sub_agent_request'"
                ),
                {"conversation_id": scope.conversation_id, "call_id": scope.agent_call_id},
            )
        ).one_or_none()
    if request is None or request.parent_call_id is None:
        raise RuntimeError(f"Delegated execution {scope.agent_call_id!r} has no persisted sub-agent request")
    return None if request.parent_call_id == request.root_call_id else request.parent_call_id


async def _new_artifact_draft(conversation_id: str, artifact_type: str) -> ArtifactDraftData | None:
    if artifact_type in INTERNAL_ARTIFACT_TYPES:
        return None
    scope = _draft_write_scope(conversation_id)
    if scope is None:
        return None
    return ArtifactDraftData(
        owner_call_id=scope.agent_call_id,
        publisher_call_id=await _draft_publisher_call_id(scope),
    )


async def _content_write_target(db: Any, artifact_id: str) -> ArtifactData | None:
    current = await ArtifactReadStore(db).get_artifact(artifact_id)
    if current is None or current.artifact_type in INTERNAL_ARTIFACT_TYPES:
        return current
    scope = _draft_write_scope(current.conversation_id)
    if scope is None:
        return current
    if current.draft is not None:
        if current.draft.owner_call_id != scope.agent_call_id:
            raise ArtifactDraftAccessError(artifact_id)
        return current
    revision = await ArtifactReadStore(db).get_artifact_draft_revision(artifact_id, scope.agent_call_id)
    if revision is not None:
        return revision
    return await ArtifactStore(db).fork_artifact_draft_revision(
        artifact_id,
        draft_id=_new_artifact_id(),
        conversation_id=scope.conversation_id,
        owner_call_id=scope.agent_call_id,
        publisher_call_id=await _draft_publisher_call_id(scope),
    )


class ArtifactDraftAccessError(ValueError):
    """Another execution's unpublished draft is not writable from this execution."""

    def __init__(self, artifact_id: str) -> None:
        super().__init__(f"Artifact {artifact_id!r} is another execution's unpublished draft")


def artifact_creator_part_id(call_id: str) -> str:
    """The ``created_by_part_id`` / ``updated_by_part_id`` stamped for an agent ``call_id``.

    The streaming pipeline records the producing agent turn on each artifact
    under this derived id so rejected or superseded turns can find their rows.
    """
    return f"{_ARTIFACT_CREATOR_PART_PREFIX}{call_id}"


class ArtifactService:
    """Service for managing artifacts and their states."""

    @staticmethod
    def is_internal_artifact_type(artifact_type: str) -> bool:
        return artifact_type in INTERNAL_ARTIFACT_TYPES

    @staticmethod
    async def _update_state_with_events_core_and_action_events(
        artifact_id: str,
        run_update: Callable[[Any, ArtifactStateSystemEventBuilder, Any], Awaitable[Any]],
        not_found_result: Any,
        *,
        db: Any | None = None,
        current: ArtifactData | None = None,
    ) -> tuple[Any, list[dict[str, Any]], ConversationMarkerData | None]:
        database = db or await get_database()
        artifact = current or await ArtifactReadStore(database).get_artifact(artifact_id)
        if artifact is None:
            return not_found_result, [], None
        spec, summarizer = await _load_artifact_context_spec(database, artifact.artifact_type)
        if spec is None:
            raise RuntimeError(f"Artifact type {artifact.artifact_type!r} is missing from the catalog")

        review_projection = artifact_review_marker_projection(spec)
        projector = review_projection.projector
        projected_marker: ConversationMarkerData | None = None

        def _capture_review_marker(
            updated_artifact: ArtifactData,
            existing_marker: ConversationMarkerData | None,
        ) -> ConversationMarkerData | None:
            nonlocal projected_marker
            if projector is None:
                return None
            projected_marker = projector(updated_artifact, existing_marker)
            return projected_marker

        build_action_events = _build_artifact_action_event_builder(spec, summarizer)
        action_events: list[dict[str, Any]] = []

        async def _capture_action_events(
            updated_artifact: ArtifactData,
            previous_state: dict[str, Any],
        ) -> list[dict[str, Any]]:
            nonlocal action_events
            action_events = await build_action_events(updated_artifact, previous_state)
            return action_events

        result = await run_update(
            database,
            _capture_action_events,
            replace(
                review_projection,
                projector=_capture_review_marker if projector is not None else None,
            ),
        )
        return result, action_events, projected_marker

    @staticmethod
    async def create_artifact(
        conversation_id: str,
        artifact_type: str,
        content: JsonObject,
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: JsonObject | None = None,
        validate_content: bool = True,
    ) -> ArtifactData:
        """Create a new artifact.

        Args:
            conversation_id: The conversation this artifact belongs to
            artifact_type: Type of artifact (e.g., "draft_email", "draft_meeting_invite")
            content: Structured artifact data (to, subject, body, etc.)
            created_by_part_id: The agent call_id / part that created this artifact
            artifact_id: Optional custom ID (generates "art_" prefixed UUID if not provided)
            state: Optional initial state (defaults to empty dict)
            validate_content: When True, content is normalized/validated through
                the artifact type's declared schema before persistence. Streaming
                callers pass False because partial/placeholder content is not yet
                schema-complete.

        Returns:
            The created ArtifactData
        """
        db = await get_database()
        normalized_content = (
            await _validate_content_for_persistence(
                db, artifact_type, content, conversation_id=conversation_id, previous=None
            )
            if validate_content
            else content
        )
        normalized_state = normalize_artifact_state(artifact_type, state if state is not None else {})
        artifact = _new_artifact_data(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=normalized_content,
            created_by_part_id=created_by_part_id,
            artifact_id=artifact_id,
            state=normalized_state,
            draft=await _new_artifact_draft(conversation_id, artifact_type),
        )
        return await ArtifactStore(db).create_artifact(
            artifact,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                artifact_type,
                allow_missing_resolved=True,
            ),
        )

    @staticmethod
    async def create_artifact_with_context(
        conversation_id: str,
        artifact_type: str,
        content: JsonObject,
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: JsonObject | None = None,
        validate_content: bool = True,
        write_context: bool = True,
    ) -> ArtifactData:
        """Create a new artifact and persist its replay summary in the same transaction.

        A type that declares ``after_create`` is saved executing, and its hook starts in the background once the
        artifact is committed.
        """
        db = await get_database()
        normalized_content = (
            await _validate_content_for_persistence(
                db, artifact_type, content, conversation_id=conversation_id, previous=None
            )
            if validate_content
            else content
        )
        default = get_artifact_default(artifact_type)
        after_create = default.after_create if default is not None and validate_content else None
        initial_state = state if state is not None else {}
        if after_create is not None:
            initial_state = {**initial_state, "stream_status": "executing"}
        normalized_state = normalize_artifact_state(artifact_type, initial_state)
        artifact = _new_artifact_data(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=normalized_content,
            created_by_part_id=created_by_part_id,
            artifact_id=artifact_id,
            state=normalized_state,
            draft=await _new_artifact_draft(conversation_id, artifact_type),
        )
        review_marker_projection = await ArtifactService._build_review_marker_projection(
            db, artifact_type, allow_missing_resolved=True
        )
        if write_context and artifact.draft is None:
            system_events = await _build_artifact_summary_events(db, artifact, normalized_content, normalized_state)
            created = await ArtifactStore(db).create_artifact_with_system_events(
                artifact,
                system_events,
                review_marker_projection=review_marker_projection,
            )
        else:
            created = await ArtifactStore(db).create_artifact(
                artifact,
                review_marker_projection=review_marker_projection,
            )
        if after_create is not None:
            fire_and_forget(
                _run_after_create(after_create, created),
                description=f"{artifact_type} after_create for {created.id}",
            )
        return created

    @staticmethod
    async def get_artifact(artifact_id: str) -> ArtifactData | None:
        """Get an artifact as the current execution sees it.

        A draft is visible only to the execution that owns it; that execution reads its own draft revision in
        place of the published artifact it revises. Every other reader sees published artifacts only.
        """
        db = await get_database()
        artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
        if artifact is None:
            return None
        scope = current_artifact_authoring_scope()
        if artifact.draft is not None:
            owned = scope is not None and scope.agent_call_id == artifact.draft.owner_call_id
            return artifact if owned else None
        if scope is not None and scope.writes_drafts and scope.conversation_id == artifact.conversation_id:
            revision = await ArtifactReadStore(db).get_artifact_draft_revision(artifact_id, scope.agent_call_id)
            if revision is not None:
                return revision
        return artifact

    @staticmethod
    async def present_artifact(artifact_id: str, *, presenter: ArtifactAuthoringScope) -> str:
        if presenter.defer_publication:
            raise ValueError("Publish private response artifacts only after the candidate is accepted")
        artifact = await ArtifactService.select_artifact_for_presentation(artifact_id, presenter=presenter)
        if artifact is None:
            return artifact_id
        return await ArtifactService.publish_selected_artifact(artifact, presenter=presenter)

    @staticmethod
    async def select_artifact_for_presentation(
        artifact_id: str, *, presenter: ArtifactAuthoringScope
    ) -> ArtifactData | None:
        db = await get_database()
        artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
        if artifact is None or artifact.conversation_id != presenter.conversation_id:
            return None
        artifact = artifact.model_copy(deep=True)
        draft = artifact.draft
        if draft is None:
            return artifact
        if draft.owner_call_id == presenter.agent_call_id:
            return artifact
        expected_publisher = presenter.agent_call_id if presenter.delegated else None
        if draft.publisher_call_id != expected_publisher:
            raise ArtifactPresentationContractError(
                f"Artifact {artifact_id!r} is a draft of a sub-agent you did not delegate to; "
                "only that sub-agent's caller can present it."
            )
        return artifact

    @staticmethod
    async def publish_selected_artifact(artifact: ArtifactData, *, presenter: ArtifactAuthoringScope) -> str:
        if presenter.defer_publication:
            raise ValueError("Publish private response artifacts only after the candidate is accepted")
        if artifact.conversation_id != presenter.conversation_id:
            raise ArtifactPresentationContractError("An artifact can only be published in its own conversation")
        artifact_id = artifact.id
        draft = artifact.draft
        if draft is None:
            return artifact_id
        if draft.owner_call_id == presenter.agent_call_id and presenter.delegated:
            return artifact_id
        expected_publisher = presenter.agent_call_id if presenter.delegated else None
        if draft.owner_call_id != presenter.agent_call_id and draft.publisher_call_id != expected_publisher:
            raise ArtifactPresentationContractError("Only the owning execution or its caller may publish a draft")
        db = await get_database()
        try:
            if presenter.delegated:
                await ArtifactStore(db).promote_artifact_draft(
                    artifact_id,
                    owner_call_id=draft.owner_call_id,
                    selected_draft=artifact,
                    presenter_call_id=presenter.agent_call_id,
                    publisher_call_id=await _draft_publisher_call_id(presenter),
                )
                return artifact_id
            if draft.of_artifact_id is None:
                spec, summarizer = await _load_artifact_context_spec(db, artifact.artifact_type)

                async def _summary_events(published: ArtifactData) -> list[dict[str, Any]]:
                    return _build_artifact_summary_events_from_spec(
                        spec, summarizer, published, published.content, published.state
                    )

                await ArtifactStore(db).publish_artifact_draft(
                    artifact_id,
                    owner_call_id=draft.owner_call_id,
                    selected_draft=artifact,
                    system_event_builder=_summary_events,
                    review_marker_projection=await ArtifactService._build_review_marker_projection(
                        db, artifact.artifact_type
                    ),
                )
                return artifact_id
            await ArtifactService.update_artifact_content_state_with_context(
                draft.of_artifact_id,
                artifact.content,
                artifact.state,
                artifact.updated_by_part_id or artifact.created_by_part_id or draft.owner_call_id,
                validate_content=False,
                expected_content_hash=draft.base_content_hash,
                published_draft_revision_id=artifact_id,
                selected_draft=artifact,
            )
            return draft.of_artifact_id
        except ArtifactContentConflict as exc:
            raise ArtifactDraftConflictError(
                f"Cannot present artifact {artifact_id!r}: {exc} The selected draft or its published base changed, "
                "so it was not overwritten. "
                "Tell the user and offer to redo the change on the current version."
            ) from exc

    @staticmethod
    async def get_artifacts_by_conversation(conversation_id: str) -> list[ArtifactData]:
        """Get all artifacts for a conversation."""
        db = await get_database()
        return await ArtifactReadStore(db).get_artifacts_by_conversation(conversation_id)

    @staticmethod
    async def list_listed_conversation_artifacts(conversation_id: str, *, limit: int) -> list[ArtifactData]:
        """The first ``limit`` client-listed artifacts of a conversation in creation order; internal types excluded."""
        db = await get_database()
        return await ArtifactReadStore(db).get_artifacts_by_conversation(
            conversation_id, exclude_artifact_types=sorted(INTERNAL_ARTIFACT_TYPES), limit=limit
        )

    @staticmethod
    async def presented_artifact_descriptors(
        conversation_id: str,
        artifact_ids: Sequence[str],
    ) -> list[PresentedArtifactDescriptor]:
        """Describe exact artifacts selected in an agent response."""
        if not artifact_ids:
            return []
        db = await get_database()
        artifacts_by_id = {
            artifact.id: artifact
            for artifact in await ArtifactReadStore(db).get_artifacts_by_ids(conversation_id, artifact_ids)
        }
        descriptors: list[PresentedArtifactDescriptor] = []
        untitled_custom_types = sorted(
            {
                artifact.artifact_type
                for artifact in artifacts_by_id.values()
                if is_generated_custom_artifact_type(artifact.artifact_type)
                and not (isinstance(artifact.content.get("title"), str) and artifact.content["title"].strip())
            }
        )
        custom_labels = await get_artifact_labels(db, untitled_custom_types) if untitled_custom_types else {}
        for artifact_id in artifact_ids:
            artifact = artifacts_by_id.get(artifact_id)
            if artifact is None:
                # Persisted markers can outlive a user-deleted artifact. Its
                # renderer surfaces the unavailable state without a descriptor.
                continue
            if artifact.artifact_type in INTERNAL_ARTIFACT_TYPES:
                raise ArtifactPresentationContractError(
                    f"Internal artifact {artifact_id!r} cannot be presented to the user."
                )
            descriptor: PresentedArtifactDescriptor = {
                "artifact_id": artifact.id,
                "artifact_type": artifact.artifact_type,
            }
            title = artifact_title(artifact.content)
            if is_generated_custom_artifact_type(artifact.artifact_type):
                title_value = artifact.content.get("title")
                title = title_value if isinstance(title_value, str) and title_value.strip() else None
                if title is None:
                    title = custom_labels.get(artifact.artifact_type, "Custom Artifact")
            if title is not None:
                descriptor["title"] = title
            descriptors.append(descriptor)
        return descriptors

    @staticmethod
    async def get_artifacts_by_type(
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list[ArtifactData]:
        """Get artifacts filtered by type, optionally scoped to a conversation."""
        db = await get_database()
        return await ArtifactReadStore(db).get_artifacts_by_type(artifact_type, conversation_id=conversation_id)

    @staticmethod
    async def list_artifacts_for_user(
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        limit: int = 50,
        after: tuple[datetime, str] | None = None,
        legacy_offset: int = 0,
    ) -> tuple[list[ArtifactData], int]:
        """Artifacts in conversations accessible to ``user_id``, newest first after ``after``, and their total."""
        db = await get_database()
        excluded = tuple(INTERNAL_ARTIFACT_TYPES)
        scope_partition_key = current_runtime_scope_partition()
        artifacts, total = await asyncio.gather(
            ArtifactStore(db).list_artifacts_for_user(
                user_id,
                artifact_type=artifact_type,
                state=state,
                exclude_artifact_types=excluded,
                limit=limit,
                after=after,
                scope_partition_key=scope_partition_key,
                legacy_offset=legacy_offset,
            ),
            ArtifactStore(db).count_artifacts_for_user(
                user_id,
                artifact_type=artifact_type,
                state=state,
                exclude_artifact_types=excluded,
                scope_partition_key=scope_partition_key,
            ),
        )
        return artifacts, total

    @staticmethod
    async def supersede_streamed_artifacts(artifact_ids: list[str]) -> None:
        """Retire rejected drafts, continuing with other drafts after a storage failure."""
        for artifact_id in artifact_ids:
            try:
                artifact = await ArtifactService.get_artifact(artifact_id)
                if artifact is None or artifact.state.get("stream_status") == "error":
                    continue
                await ArtifactService.update_artifact_state(
                    artifact_id, terminal_artifact_state(artifact.artifact_type, "error")
                )
            except (OSError, DBAPIError, SQLAlchemyTimeoutError):
                logger.warning(
                    f"Failed to supersede rejected-draft artifact {artifact_id}",
                    exc_info=True,
                    event="artifact.supersede_failed",
                )

    @staticmethod
    async def delete_artifact(artifact_id: str) -> bool:
        """Hard-delete an artifact instance."""
        db = await get_database()
        return await ArtifactStore(db).delete_artifact(artifact_id)

    @staticmethod
    async def update_artifact_state(
        artifact_id: str,
        state: JsonObject,
    ) -> ArtifactData | None:
        """Update an artifact's state (user interaction state).

        This is called when users interact with artifacts (e.g., clicking "Send"
        on an email draft). The state is merged with existing state.

        Args:
            artifact_id: The artifact to update
            state: State to merge (e.g., {"sent": true, "sent_at": "2026-01-24T10:30:00Z"})

        Returns:
            Updated ArtifactData or None if artifact not found
        """
        db = await get_database()
        current = await ArtifactReadStore(db).get_artifact(artifact_id)
        if current is None:
            return None
        return await ArtifactStore(db).update_artifact_state(
            artifact_id,
            state,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                current.artifact_type,
            ),
        )

    @staticmethod
    async def update_artifact_state_and_record_action_events(
        artifact_id: str,
        state: JsonObject,
        system_events: Sequence[JsonObject] = (),
    ) -> ArtifactData | None:
        """Merge backend action state and record derived action events atomically."""
        artifact, _action_events = await ArtifactService.update_artifact_state_and_record_action_events_with_events(
            artifact_id,
            state,
            system_events=system_events,
        )
        return artifact

    @staticmethod
    async def update_artifact_state_and_record_action_events_with_events(
        artifact_id: str,
        state: JsonObject,
        system_events: Sequence[JsonObject] = (),
    ) -> tuple[ArtifactData | None, list[JsonObject]]:
        """Merge backend action state and return the exact derived action events recorded."""
        result, action_events, _marker = await ArtifactService._update_state_with_events_core_and_action_events(
            artifact_id,
            lambda db, event_builder, marker_projection: ArtifactStore(db).update_artifact_state_and_system_events(
                artifact_id,
                state,
                system_events=system_events,
                system_event_builder=event_builder,
                review_marker_projection=marker_projection,
            ),
            None,
        )
        if result is None:
            return None, []
        artifact, _previous = result
        return artifact, action_events

    @staticmethod
    async def update_artifact_state_and_record_action_events_if_matches(
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        system_events: Sequence[JsonObject] = (),
        *,
        expected_content: JsonObject | None = None,
    ) -> tuple[ArtifactData | None, JsonObject, bool]:
        """Merge backend action state and record derived action events when current state matches."""
        (
            artifact,
            previous_state,
            matched,
            _action_events,
            _marker,
        ) = await ArtifactService.update_artifact_state_and_record_action_events_if_matches_with_events(
            artifact_id,
            state,
            expected_state,
            system_events=system_events,
            expected_content=expected_content,
        )
        return artifact, previous_state, matched

    @staticmethod
    async def update_artifact_state_and_record_action_events_if_matches_with_events(
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        system_events: Sequence[JsonObject] = (),
        *,
        expected_content: JsonObject | None = None,
    ) -> tuple[
        ArtifactData | None,
        JsonObject,
        bool,
        list[JsonObject],
        ConversationMarkerData | None,
    ]:
        """Conditionally merge backend action state and return its events and review marker."""
        result, action_events, marker = await ArtifactService._update_state_with_events_core_and_action_events(
            artifact_id,
            lambda db, event_builder, marker_projection: ArtifactStore(
                db
            ).update_artifact_state_and_system_events_if_matches(
                artifact_id,
                state,
                expected_state,
                system_events=system_events,
                expected_content=expected_content,
                system_event_builder=event_builder,
                review_marker_projection=marker_projection,
            ),
            (None, {}, False),
        )
        artifact, previous_state, matched = result
        return artifact, previous_state, matched, action_events, marker

    @staticmethod
    async def update_artifact_state_if_matches(
        artifact_id: str,
        state: JsonObject,
        expected_state: JsonObject,
        *,
        expected_content: JsonObject | None = None,
    ) -> tuple[ArtifactData | None, JsonObject, bool]:
        """Update artifact state only when selected current state values match."""
        db = await get_database()
        current = await ArtifactReadStore(db).get_artifact(artifact_id)
        if current is None:
            return None, {}, False
        artifact, previous, updated = await ArtifactStore(db).update_artifact_state_if_matches(
            artifact_id,
            state,
            expected_state,
            expected_content=expected_content,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                current.artifact_type,
            ),
        )
        return artifact, previous, updated

    @staticmethod
    async def update_artifact_state_for_user(
        artifact_id: str,
        state: JsonObject,
        user_id: str,
    ) -> ArtifactData | None:
        """Update artifact state for an authorized user and record action events."""
        artifact, _action_events, _marker = await ArtifactService.update_artifact_state_for_user_with_action_events(
            artifact_id,
            state,
            user_id,
        )
        return artifact

    @staticmethod
    async def update_artifact_state_for_user_with_action_events(
        artifact_id: str,
        state: JsonObject,
        user_id: str,
    ) -> tuple[ArtifactData | None, list[JsonObject], ConversationMarkerData | None]:
        """Update state and return its action events and review-marker projection."""
        db = await get_database()
        artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
        if not artifact or artifact.draft is not None:
            return None, [], None
        if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
            return None, [], None

        has_access = await ConversationGrantStore(db).verify_artifact_mutation_access(
            artifact.conversation_id,
            artifact.id,
            user_id,
        )
        if not has_access:
            return None, [], None

        _reject_server_managed_user_state(artifact.artifact_type, state)

        if artifact.artifact_type == "html_canvas" and "html_chart_export" in state:
            capture = state["html_chart_export"]
            if (
                not isinstance(capture, dict)
                or set(capture) != {"file_id", "source_hash", "renderer_version"}
                or not isinstance(capture.get("file_id"), str)
                or not capture["file_id"]
                or type(capture.get("renderer_version")) is not int
                or capture["renderer_version"] != HTML_CHART_RENDERER_VERSION
            ):
                raise ArtifactStateValidationError(
                    "html_canvas",
                    [
                        {
                            "loc": ("html_chart_export",),
                            "msg": "Invalid native chart export receipt",
                            "type": "value_error",
                        }
                    ],
                )
            if capture.get("source_hash") != html_chart_source_hash(artifact.content.get("html", "")):
                raise ArtifactContentConflict("The canvas changed while its charts were rendering.")
            (
                updated,
                _previous,
                matched,
                events,
                marker,
            ) = await ArtifactService.update_artifact_state_and_record_action_events_if_matches_with_events(
                artifact_id, state, {}, expected_content=artifact.content
            )
            if not matched:
                raise ArtifactContentConflict("The canvas changed while its charts were rendering.")
            return updated, events, marker

        result, action_events, marker = await ArtifactService._update_state_with_events_core_and_action_events(
            artifact_id,
            lambda db, event_builder, marker_projection: ArtifactStore(db).update_artifact_state_and_system_events(
                artifact_id,
                state,
                system_event_builder=event_builder,
                review_marker_projection=marker_projection,
            ),
            None,
            db=db,
            current=artifact,
        )
        if result is None:
            return None, [], None
        artifact, _previous = result
        return artifact, action_events, marker

    @staticmethod
    async def update_artifact_content(
        artifact_id: str,
        content: JsonObject,
        updated_by_part_id: str,
        expected_version: int | None = None,
        validate_content: bool = True,
        bump_conversation_activity: bool = True,
    ) -> ArtifactData | None:
        """Update an artifact's content (agent updating an existing artifact).

        This is called when the agent updates an existing artifact (e.g., revising
        an email draft). The content is replaced entirely.

        Args:
            artifact_id: The artifact to update
            content: New content to replace existing content
            updated_by_part_id: The agent call_id / part that made this update
            expected_version: If set, reject the update when the current content's
                ``version`` field doesn't match (optimistic locking).
            validate_content: When True, content is normalized/validated through
                the artifact type's declared schema before persistence. Streaming
                callers pass False because partial content is not yet
                schema-complete.
            bump_conversation_activity: When True, refresh the parent
                conversation's activity/replay metadata. Streaming callers pass
                False for partial checkpoints so draft chunks do not reorder the
                conversation list or repeatedly wake replay consumers.

        Returns:
            Updated ArtifactData or None if artifact not found

        Raises:
            ValueError: if expected_version doesn't match the stored version
        """
        db = await get_database()
        current = await _content_write_target(db, artifact_id)
        if current is None:
            return None
        artifact_id = current.id
        if validate_content:
            content = await _validate_content_for_persistence(
                db,
                current.artifact_type,
                content,
                conversation_id=current.conversation_id,
                previous=current.content if isinstance(current.content, dict) else None,
            )
        return await ArtifactStore(db).update_artifact_content(
            artifact_id,
            content,
            updated_by_part_id,
            expected_version,
            bump_conversation_activity=bump_conversation_activity,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                current.artifact_type,
            ),
        )

    @staticmethod
    async def merge_artifact_content(
        artifact_id: str,
        content_delta: JsonObject,
        updated_by_part_id: str,
        base_content: JsonObject | None = None,
    ) -> ArtifactData | None:
        """Patch generated content fields into the locked current artifact content.

        ``content_delta`` is the field set produced by an async tool step, and it
        is merged into the artifact row's current content inside
        ``update_artifact_content``'s row lock. When ``base_content`` is provided,
        each delta key is applied only if the stored value still matches that
        starting snapshot; concurrent user edits to the same key win. An absent
        base key is distinct from a current explicit null.
        """
        db = await get_database()
        current = await _content_write_target(db, artifact_id)
        if current is None:
            return None
        artifact_id = current.id
        return await ArtifactStore(db).update_artifact_content(
            artifact_id,
            content_delta,
            updated_by_part_id,
            merge_content=True,
            merge_content_base=base_content,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                current.artifact_type,
            ),
        )

    @staticmethod
    async def update_artifact_content_state_with_context(
        artifact_id: str,
        content: JsonObject,
        state: JsonObject,
        updated_by_part_id: str,
        *,
        validate_content: bool = True,
        write_context: bool = True,
        expected_content_hash: str | None = None,
        published_draft_revision_id: str | None = None,
        selected_draft: ArtifactData | None = None,
        server_managed_write: bool = False,
    ) -> ArtifactData | None:
        """Replace content, merge state, and persist summary context atomically.

        A publication verifies the private selection before applying the existing server-managed content
        protection and state merge to the locked published row; selection never bypasses those policies.
        ``server_managed_write`` marks a write by the server step that owns the type's server-managed content
        keys, which that protection would otherwise refuse for a model-authored type.
        """
        if (published_draft_revision_id is None) != (selected_draft is None):
            raise ValueError("Draft publication requires exactly its selected draft snapshot")
        db = await get_database()
        current = await _content_write_target(db, artifact_id)
        if current is None:
            if selected_draft is not None:
                raise ArtifactContentConflict("The published artifact no longer exists")
            return None
        artifact_id = current.id

        protect_action_content = is_llm_authored_artifact_type(current.artifact_type) and not server_managed_write
        if protect_action_content:
            content = _preserve_server_managed_content(current.artifact_type, current.content, content, current.state)
        normalized_content = (
            await _validate_content_for_persistence(
                db,
                current.artifact_type,
                content,
                conversation_id=current.conversation_id,
                previous=current.content if isinstance(current.content, dict) else None,
            )
            if validate_content
            else content
        )
        spec, summarizer = (
            await _load_artifact_context_spec(db, current.artifact_type) if write_context else (None, None)
        )

        async def _build_locked_summary_events(updated_artifact: ArtifactData) -> list[dict[str, Any]]:
            updated_state = updated_artifact.state if isinstance(updated_artifact.state, dict) else {}
            updated_content = updated_artifact.content if isinstance(updated_artifact.content, dict) else {}
            return _build_artifact_summary_events_from_spec(
                spec,
                summarizer,
                updated_artifact,
                updated_content,
                updated_state,
            )

        def _protect_locked_content(locked: ArtifactData) -> dict[str, Any]:
            return _preserve_server_managed_content(
                locked.artifact_type, locked.content, normalized_content, locked.state
            )

        artifact = await ArtifactStore(db).update_artifact_content_state_with_system_events(
            artifact_id,
            selected_draft.content if selected_draft is not None else normalized_content,
            state,
            updated_by_part_id,
            expected_content_hash=expected_content_hash,
            published_draft_revision_id=published_draft_revision_id,
            selected_draft=selected_draft,
            content_transformer=_protect_locked_content if protect_action_content else None,
            system_event_builder=_build_locked_summary_events if write_context else None,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                current.artifact_type,
            ),
        )
        return artifact

    @staticmethod
    async def create_approval_artifact(request: ApprovalRequest) -> ArtifactData | None:
        """Persist a durable approval record when the request is conversation-scoped."""
        if not request.conversation_id:
            return None
        return await ArtifactService.create_artifact(
            conversation_id=request.conversation_id,
            artifact_type=APPROVAL_ARTIFACT_TYPE,
            artifact_id=request.id,
            created_by_part_id=request.call_id or request.id,
            content={
                "tool_id": request.tool_id,
                "tool_name": request.tool_name,
                "arguments": request.arguments,
                "arguments_editable": request.arguments_editable,
                "description": request.description,
                "user_id": _approval_artifact_exact_string(request.user_id, "content.user_id"),
                "agent_name": request.agent_name,
                "call_id": request.call_id,
                **({"dispatch_wait_job_id": request.dispatch_wait_job_id} if request.dispatch_wait_job_id else {}),
                "timestamp": request.timestamp.isoformat(),
                "timeout_seconds": request.timeout_seconds,
                "expires_at": request.expires_at.isoformat() if request.expires_at is not None else None,
                **(
                    {"server_evidence": request.server_evidence.model_dump(mode="json")}
                    if request.server_evidence is not None
                    else {}
                ),
            },
            state={
                "status": request.status.value,
                "escalated": request.escalated,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    @staticmethod
    def approval_request_from_artifact(artifact: ArtifactData) -> ApprovalRequest:
        """Convert an approval artifact back into the runtime approval request model."""
        if artifact.artifact_type != APPROVAL_ARTIFACT_TYPE:
            raise ValueError(f"Artifact {artifact.id} is not an approval artifact")
        content = artifact.content
        state = artifact.state
        if type(content) is not dict:
            raise TypeError(f"Approval artifact {artifact.id} content must be a JSON object")
        optional = {"server_evidence", "dispatch_wait_job_id", "arguments_editable"}
        if content.keys() - optional != _APPROVAL_REQUEST_CONTENT_FIELDS:
            raise ValueError(
                f"Approval artifact {artifact.id} content fields must be {sorted(_APPROVAL_REQUEST_CONTENT_FIELDS)}"
            )
        if type(state) is not dict:
            raise TypeError(f"Approval artifact {artifact.id} state must be a JSON object")

        tool_id = _approval_artifact_exact_string(content["tool_id"], "content.tool_id")
        tool_name = _approval_artifact_exact_string(content["tool_name"], "content.tool_name")
        arguments = content["arguments"]
        if type(arguments) is not dict or any(type(key) is not str for key in arguments):
            raise TypeError("content.arguments must be a string-keyed JSON object")
        description = _approval_artifact_optional_string(content["description"], "content.description")
        user_id = _approval_artifact_exact_string(content["user_id"], "content.user_id")
        agent_name = _approval_artifact_optional_string(content["agent_name"], "content.agent_name")
        call_id_value = content["call_id"]
        call_id = None if call_id_value is None else _approval_artifact_exact_string(call_id_value, "content.call_id")
        timestamp = _approval_artifact_datetime(content["timestamp"], "content.timestamp", optional=False)
        timeout_seconds = validate_approval_timeout_seconds(
            content["timeout_seconds"],
            field_name="content.timeout_seconds",
        )

        raw_status = state["status"]
        if type(raw_status) is not str:
            raise TypeError("state.status must be a string")
        status = ApprovalStatus(raw_status)
        escalated = state["escalated"]
        if type(escalated) is not bool:
            raise TypeError("state.escalated must be a boolean")
        if escalated and timeout_seconds is None:
            raise ValueError("An escalated approval artifact must have a timeout")
        expires_at = _approval_artifact_datetime(
            state["expires_at"] if escalated else content["expires_at"],
            "state.expires_at" if escalated else "content.expires_at",
            optional=timeout_seconds is None,
        )

        return ApprovalRequest(
            id=_approval_artifact_exact_string(artifact.id, "artifact.id"),
            tool_id=tool_id,
            tool_name=tool_name,
            arguments=arguments,
            # Older artifacts cannot prove whether their tool ran a preflight.
            arguments_editable=content.get("arguments_editable", False),
            server_evidence=content.get("server_evidence"),
            description=description,
            status=status,
            conversation_id=artifact.conversation_id,
            user_id=user_id,
            agent_name=agent_name,
            call_id=call_id,
            dispatch_wait_job_id=content.get("dispatch_wait_job_id"),
            timestamp=timestamp,
            timeout_seconds=timeout_seconds,
            expires_at=expires_at,
            escalated=escalated,
        )

    @staticmethod
    async def get_approval_request(approval_id: str) -> ApprovalRequest | None:
        """Get a persisted approval request by ID."""
        artifact = await ArtifactService.get_artifact(approval_id)
        if not artifact or artifact.artifact_type != APPROVAL_ARTIFACT_TYPE:
            return None
        return ArtifactService.approval_request_from_artifact(artifact)

    @staticmethod
    async def list_approval_requests(
        conversation_id: str | None = None,
    ) -> list[ApprovalRequest]:
        """List all persisted approval requests."""
        artifacts = await ArtifactService.get_artifacts_by_type(
            APPROVAL_ARTIFACT_TYPE,
            conversation_id=conversation_id,
        )
        return [ArtifactService.approval_request_from_artifact(artifact) for artifact in artifacts]

    @staticmethod
    async def list_pending_approval_requests(
        *,
        approver_id: str | None,
        tool_name: str | None,
        include_expired: bool,
        limit: int | None,
        after: PendingApprovalPosition | None = None,
        conversation_id: str | None = None,
        include_counts: bool = False,
    ) -> PendingApprovalPage:
        """Persisted pending approvals, escalated then newest first, filtered and paged in SQL."""
        db = await get_database()
        page = await list_pending_approval_artifacts(
            db,
            APPROVAL_ARTIFACT_TYPE,
            status=ApprovalStatus.PENDING.value,
            approver_id=approver_id,
            tool_name=tool_name,
            conversation_id=conversation_id,
            include_expired=include_expired,
            limit=limit,
            after=after,
            include_counts=include_counts,
        )
        return PendingApprovalPage(
            approvals=[ArtifactService.approval_request_from_artifact(artifact) for artifact in page.artifacts],
            total=page.total,
            expired=page.expired,
        )

    @staticmethod
    async def list_approval_timeline_states(conversation_id: str) -> list[ApprovalTimelineState]:
        artifacts = await ArtifactService.get_artifacts_by_type(APPROVAL_ARTIFACT_TYPE, conversation_id=conversation_id)
        return [ArtifactService.approval_timeline_state_from_artifact(artifact) for artifact in artifacts]

    @staticmethod
    def approval_timeline_state_from_artifact(artifact: ArtifactData) -> ApprovalTimelineState:
        request = ArtifactService.approval_request_from_artifact(artifact)
        return ApprovalTimelineState.from_request(
            request, request.status, parse_approval_datetime(artifact.state.get("responded_at"))
        )

    @staticmethod
    async def resolve_terminal_approval_markers() -> int:
        db = await get_database()
        return await ConversationMarkerStore(db).resolve_terminal_approval_markers(
            [status.value for status in ApprovalStatus if status != ApprovalStatus.PENDING]
        )

    @staticmethod
    async def update_approval_artifact_state(
        approval_id: str,
        state: JsonObject,
    ) -> ArtifactData | None:
        """Update mutable approval lifecycle state."""
        return await ArtifactService.update_artifact_state(
            approval_id,
            {
                **state,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    @staticmethod
    async def update_approval_artifact_state_if_pending(
        approval_id: str,
        state: JsonObject,
        *,
        required_dispatch_job_id: str | None = None,
    ) -> tuple[ArtifactData | None, bool]:
        """Atomically apply a terminal approval state only while it is pending."""
        db = await get_database()
        artifact, _previous_state, matched = await ArtifactStore(db).update_artifact_state_if_matches(
            approval_id,
            {
                **state,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
            {"status": ApprovalStatus.PENDING.value},
            required_approval_dispatch_job_id=required_dispatch_job_id,
            review_marker_projection=ApprovalArtifactPersistenceProjection(
                artifact_type=APPROVAL_ARTIFACT_TYPE,
            ),
        )
        return artifact, matched

    @staticmethod
    async def get_approval_response(approval_id: str) -> ApprovalResponse | None:
        """Load the winning terminal response for an approval artifact."""
        artifact = await ArtifactService.get_artifact(approval_id)
        if artifact is None or artifact.artifact_type != APPROVAL_ARTIFACT_TYPE:
            return None
        state = artifact.state
        if type(state) is not dict:
            raise TypeError(f"Approval artifact {approval_id} state must be a JSON object")
        raw_status = state["status"]
        if type(raw_status) is not str:
            raise TypeError(f"Approval artifact {approval_id} status must be a string")
        status = ApprovalStatus(raw_status)
        if status == ApprovalStatus.PENDING:
            return None
        response = ApprovalResponse.model_validate(
            {
                "request_id": approval_id,
                "status": status,
                "approver": state["approver"],
                "reason": state["reason"],
                "modified_arguments": state["modified_arguments"],
                "timestamp": state["responded_at"],
                "response_time_seconds": state["response_time_seconds"],
                "escalated": state["escalated"],
            },
            strict=True,
        )

        response.response_time_seconds = ArtifactService.approval_timeline_state_from_artifact(
            artifact
        ).response_time_seconds
        return response

    @staticmethod
    async def update_artifact_content_for_user(
        artifact_id: str,
        content: JsonObject,
        updated_by_part_id: str,
        user_id: str,
        expected_version: int | None = None,
        expected_updated_at: str | None = None,
    ) -> ArtifactData | None:
        """Update artifact content only when artifact is accessible to user.

        Returns None when the artifact does not exist or is not accessible.
        """
        db = await get_database()
        artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
        if not artifact or artifact.draft is not None:
            return None
        if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
            return None

        has_access = await ConversationGrantStore(db).verify_artifact_mutation_access(
            artifact.conversation_id,
            artifact.id,
            user_id,
        )
        if not has_access:
            return None

        current_content = artifact.content if isinstance(artifact.content, dict) else {}
        current_state = artifact.state if isinstance(artifact.state, dict) else {}
        from framework.artifacts.inline_visuals import (  # noqa: PLC0415  # LAYER-1: cycle, framework.artifacts.inline_visuals imports this module at load time
            dataset_view_name,
        )

        dataset_view = dataset_view_name(artifact.artifact_type, current_content) is not None
        if dataset_view:
            # Bind this presentation edit to the snapshot that was actually checked above,
            # even when a caller did not supply an optimistic-lock token.
            if expected_updated_at is None:
                if artifact.updated_at is None:
                    raise RuntimeError("A persisted visual artifact must have an update timestamp")
                expected_updated_at = artifact.updated_at.isoformat()
            if {"rows", "ref", "source"}.intersection(content):
                raise ArtifactContentPermissionError(artifact.artifact_type, ["dataset"])
            if "dataset" in content and not json_values_equal(content["dataset"], current_content.get("dataset")):
                raise ArtifactContentPermissionError(artifact.artifact_type, ["dataset"])
            content = {**content, "dataset": current_content["dataset"]}
        layered_map = artifact.artifact_type == "map" and current_content.get("schema_version") == 2
        if (
            artifact.artifact_type == "map"
            and not layered_map
            and (content.get("schema_version") == 2 or "datasets" in content)
        ):
            raise ArtifactContentPermissionError(artifact.artifact_type, ["datasets"])
        if layered_map:
            if expected_updated_at is None:
                if artifact.updated_at is None:
                    raise RuntimeError("A persisted map artifact must have an update timestamp")
                expected_updated_at = artifact.updated_at.isoformat()
            if "datasets" in content and not json_values_equal(content["datasets"], current_content.get("datasets")):
                raise ArtifactContentPermissionError(artifact.artifact_type, ["datasets"])
            if "geography_snapshot" in content and not json_values_equal(
                content["geography_snapshot"], current_content.get("geography_snapshot")
            ):
                raise ArtifactContentPermissionError(artifact.artifact_type, ["geography_snapshot"])
            content = {
                **content,
                "datasets": current_content["datasets"],
                "geography_snapshot": current_content.get("geography_snapshot"),
            }
        safe_content = _preserve_server_managed_content(
            artifact.artifact_type,
            current_content,
            content,
            current_state,
        )
        server_managed_content_keys = tuple(artifact_server_managed_content_keys(artifact.artifact_type))
        if dataset_view:
            # Preserve the actual locked row's snapshot if a tool rebinds while a user edits presentation.
            server_managed_content_keys += ("dataset",)
        if layered_map:
            server_managed_content_keys += ("datasets", "geography_snapshot")
        spec, summarizer = await _load_artifact_context_spec(db, artifact.artifact_type)
        if spec is None:
            raise ArtifactCatalogChangedError("This artifact type is no longer available.")
        normalized_content = (
            await _prepare_owned_content(artifact.artifact_type, safe_content, previous=current_content)
            if get_content_schema(artifact.artifact_type) is not None
            or get_artifact_default(artifact.artifact_type) is not None
            else _validate_custom_content(spec, safe_content)
        )
        await _validate_a2mdx_assets_for_content(
            db,
            artifact.artifact_type,
            normalized_content,
            conversation_id=artifact.conversation_id,
            mdx_source=spec.mdx_source,
        )

        async def _build_locked_system_events(
            updated_artifact: ArtifactData,
            previous_content: dict[str, Any],
        ) -> list[dict[str, Any]]:
            updated_state = updated_artifact.state if isinstance(updated_artifact.state, dict) else {}
            updated_content = updated_artifact.content if isinstance(updated_artifact.content, dict) else {}
            events = _build_artifact_summary_events_from_spec(
                spec,
                summarizer,
                updated_artifact,
                updated_content,
                updated_state,
            )
            user_edit_event = _build_user_content_edit_event(spec, updated_artifact, previous_content)
            if user_edit_event is not None:
                events.append(user_edit_event)
            return events

        artifact = await ArtifactStore(db).update_artifact_content_with_system_events(
            artifact_id,
            normalized_content,
            updated_by_part_id,
            preserve_content_keys=server_managed_content_keys,
            system_event_builder=_build_locked_system_events,
            expected_version=expected_version,
            expected_updated_at=expected_updated_at,
            review_marker_projection=artifact_review_marker_projection(spec),
        )
        return artifact

    @staticmethod
    async def apply_plan_ops_for_user(
        artifact_id: str,
        updates: Sequence[Any],
        updated_by_part_id: str,
        user_id: str,
    ) -> ArtifactData | None:
        """Apply user-submitted step ops to a ``draft_plan`` under the content-version
        optimistic lock.

        Reuses ``update_artifact_content_for_user`` as the version-checked persist (so
        access, normalization, atomic attribution, and summary-context writes are
        identical to the blob path) but merges item-level ops onto freshly re-read state.
        A user's edit to one step therefore no longer 409s against a concurrent agent
        write to another step; only a true same-step race surfaces a conflict. Returns
        None when the artifact is absent or inaccessible.

        Raises ``UserPlanOpError`` (wrong artifact type, agent-only op, or malformed op),
        ``PlanStepNotFoundError`` (targeted step concurrently removed), or
        ``OptimisticLockError`` (optimistic lock exhausted) for the endpoint to map to
        400/409.
        """
        db = await get_database()
        artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
        if not artifact or artifact.draft is not None:
            return None
        has_access = await ConversationGrantStore(db).verify_artifact_mutation_access(
            artifact.conversation_id,
            artifact.id,
            user_id,
        )
        if not has_access:
            return None
        if artifact.artifact_type != PLAN_ARTIFACT_TYPE:
            raise plans.UserPlanOpError(f"Step ops are only supported for {PLAN_ARTIFACT_TYPE} artifacts")
        for update in updates:
            if update.operation not in plans.USER_PLAN_OPERATIONS:
                raise plans.UserPlanOpError(
                    f"operation {update.operation.value} is not available for user plan edits; "
                    "use set_status to change status"
                )

        async def _persist(target_id: str, content: dict[str, Any], expected_version: int) -> ArtifactData | None:
            return await ArtifactService.update_artifact_content_for_user(
                artifact_id=target_id,
                content=content,
                updated_by_part_id=updated_by_part_id,
                user_id=user_id,
                expected_version=expected_version,
            )

        try:
            result = await plans.apply_plan_step_updates(
                artifact=artifact,
                updates=list(updates),
                persist=_persist,
                reload_artifact=ArtifactService.get_artifact,
            )
        except plans.PlanArtifactMissingError:
            return None

        return result.updated_artifact

    @staticmethod
    async def _build_review_marker_projection(
        db: Any,
        artifact_type: str,
        *,
        allow_missing_resolved: bool = False,
    ) -> ArtifactPersistenceProjection:
        if ArtifactService.is_internal_artifact_type(artifact_type):
            return InternalArtifactPersistenceProjection(
                artifact_type=artifact_type,
            )

        return await build_review_marker_projection(
            db,
            artifact_type,
            allow_missing_resolved=allow_missing_resolved,
        )
