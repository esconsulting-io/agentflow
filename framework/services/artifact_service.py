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
from typing import Any, Sequence
import uuid

from framework.artifacts.catalog import get_artifact
from framework.artifacts.context_writer import (
    _artifact_id_hint,
    build_artifact_action_event_payload,
    build_artifact_summary_event_payload,
)
from framework.artifacts.custom_renderer import CustomArtifactRenderSpec, validate_custom_artifact_content
from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from framework.artifacts.json_contract import json_values_equal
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
from framework.artifacts.summarizers import artifact_title
from framework.database.base import (
    ArtifactData,
    ArtifactPersistenceProjection,
    ConversationMarkerData,
    InternalArtifactPersistenceProjection,
)
from framework.database.connection import get_database
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalRequest, ApprovalStatus
from framework.utils.datetime_utils import iso_or_none

logger = get_logger()

APPROVAL_ARTIFACT_TYPE = "approval_request"
INTERNAL_ARTIFACT_TYPES = frozenset({APPROVAL_ARTIFACT_TYPE})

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
_SERVER_MANAGED_STATE_KEYS_BY_TYPE: dict[str, frozenset[str]] = {
    "draft_artifact_renderer": frozenset(
        {
            "saved",
            "saved_at",
            "saved_artifact_id",
        }
    ),
    "draft_linear_issue": frozenset(
        {
            "created",
            "created_at",
            "issue_id",
            "issue_identifier",
            "issue_url",
        }
    ),
    "automation": frozenset(
        {
            "last_operation",
            "last_operation_at",
            "launched",
            "paused",
            "deleted",
            "sync_status",
            "last_error",
        }
    ),
    "crm_change": frozenset(
        {
            "applied_record_id",
            "writeback_status",
            "writeback_target_crms",
        }
    ),
    "draft_custom_field": frozenset(
        {
            "created_field_id",
            "created_field_name",
            "warehouse_synced",
        }
    ),
}
_SERVER_MANAGED_CONTENT_KEYS_BY_TYPE: dict[str, frozenset[str]] = {
    "automation": frozenset(
        {
            "journeyUuid",
            "name",
            "status",
            "metadata",
            "workflowType",
            "objectType",
            "triggers",
            "graphSummary",
            "route",
            "nextRun",
            "lastRun",
            "lastError",
            "activeVersion",
            "deleted",
        }
    ),
    "podcast_episode": frozenset(
        {
            "audio_content_type",
            "audio_file_id",
            "audio_filename",
            "duration_seconds",
            "script_model",
            "size_bytes",
        }
    ),
}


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


def _reject_server_managed_user_state(artifact_type: str, state: dict[str, Any]) -> None:
    managed_keys = (
        _SERVER_MANAGED_STATE_KEYS
        | _SERVER_MANAGED_STATE_KEYS_BY_TYPE.get(artifact_type, frozenset())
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
    if content_locked and not json_values_equal(next_content, current_content):
        changed_keys = sorted(
            key
            for key in set(current_content) | set(next_content)
            if key not in current_content
            or key not in next_content
            or not json_values_equal(current_content[key], next_content[key])
        )
        raise ArtifactContentPermissionError(artifact_type, changed_keys)

    managed_keys = _SERVER_MANAGED_CONTENT_KEYS_BY_TYPE.get(artifact_type, frozenset())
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


def _normalize_content_for_persistence(artifact_type: str, content: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_artifact_content(artifact_type, content)
    if artifact_type in {"html_canvas", "magazine"}:
        try:
            validate_html_canvas_document(normalized.get("html"))
        except HtmlValidationError as exc:
            raise ArtifactContentValidationError(
                artifact_type,
                [{"loc": ("html",), "msg": str(exc), "type": "value_error.html_safety"}],
            ) from exc
    elif artifact_type == "motion_html_canvas":
        try:
            result = validate_html_canvas_document(normalized.get("html"), require_motion=True)
        except HtmlValidationError as exc:
            raise ArtifactContentValidationError(
                artifact_type,
                [{"loc": ("html",), "msg": str(exc), "type": "value_error.html_safety"}],
            ) from exc
        normalized["duration_seconds"] = result.duration_seconds
        normalized["frame_count"] = result.frame_count
    return normalized


async def _validate_content_for_persistence(db: Any, artifact_type: str, content: dict[str, Any]) -> dict[str, Any]:
    if get_content_schema(artifact_type) is not None or get_artifact_default(artifact_type) is not None:
        return _normalize_content_for_persistence(artifact_type, content)
    spec = await get_artifact(
        db,
        artifact_type,
        include_unavailable=True,
        include_deleted_renderer=True,
    )
    if spec is None or spec.render_spec is None:
        return content
    try:
        render_spec = CustomArtifactRenderSpec.model_validate(spec.render_spec)
        validate_custom_artifact_content(render_spec, content)
    except ValueError as exc:
        raise ArtifactContentValidationError(
            artifact_type,
            [{"loc": ("content",), "msg": str(exc), "type": "value_error.custom_artifact_content"}],
        ) from exc
    return content


async def _load_artifact_context_spec(db: Any, artifact_type: str) -> tuple[Any | None, Any | None]:
    from framework.artifacts import get_artifact
    from framework.artifacts.summarizers import get_summarizer

    spec = await get_artifact(
        db,
        artifact_type,
        include_unavailable=True,
        include_deleted_renderer=True,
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
    from framework.artifacts import derive_status

    if spec is None or summarizer is None:
        return []
    summary_dict = summarizer(content)
    if not summary_dict:
        return []

    summary = f"{_artifact_id_hint(artifact.id, artifact.artifact_type)}\n{_serialize_replay_summary(summary_dict)}"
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
    summary = json.dumps(summary_dict, ensure_ascii=False, default=str)
    if len(summary.encode("utf-8")) <= _MAX_ARTIFACT_REPLAY_SUMMARY_BYTES:
        return summary
    return json.dumps(
        {
            "title": str(summary_dict.get("title") or "Artifact summary"),
            "summary_omitted": "artifact summary exceeded replay size limit",
        },
        ensure_ascii=False,
    )


def _state_action_flag(type_name: str, action_name: str, value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise ArtifactStateValidationError(
        type_name,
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


def _new_artifact_data(
    *,
    conversation_id: str,
    artifact_type: str,
    content: dict[str, Any],
    created_by_part_id: str,
    artifact_id: str | None,
    state: dict[str, Any],
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id or f"art_{uuid.uuid4().hex[:12]}",
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=content,
        state=state,
        created_by_part_id=created_by_part_id,
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


def artifact_creator_part_id(call_id: str) -> str:
    """The ``created_by_part_id`` / ``updated_by_part_id`` stamped for an agent ``call_id``.

    The streaming pipeline records the producing agent turn on each artifact
    under this derived id; ``produced_artifacts_for_run`` matches against the
    same ids to tie artifacts back to a run's calls.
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
        run_update: Callable[[Any, Callable[..., list[dict[str, Any]]], Any], Awaitable[Any]],
        not_found_result: Any,
        *,
        db: Any | None = None,
        current: ArtifactData | None = None,
    ) -> tuple[Any, list[dict[str, Any]], ConversationMarkerData | None]:
        database = db or await get_database()
        artifact = current or await database.get_artifact(artifact_id)
        if artifact is None:
            return not_found_result, [], None
        spec, summarizer = await _load_artifact_context_spec(database, artifact.artifact_type)
        if spec is None:
            raise RuntimeError(f"Artifact type {artifact.artifact_type!r} is missing from the catalog")
        from framework.services.artifact_review_markers import artifact_review_marker_projection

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
        content: dict[str, Any],
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict[str, Any] | None = None,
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
            await _validate_content_for_persistence(db, artifact_type, content) if validate_content else content
        )
        normalized_state = normalize_artifact_state(artifact_type, state if state is not None else {})
        artifact = _new_artifact_data(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=normalized_content,
            created_by_part_id=created_by_part_id,
            artifact_id=artifact_id,
            state=normalized_state,
        )
        return await db.create_artifact(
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
        content: dict[str, Any],
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict[str, Any] | None = None,
        validate_content: bool = True,
        write_context: bool = True,
    ) -> ArtifactData:
        """Create a new artifact and persist its replay summary in the same transaction."""
        db = await get_database()
        normalized_content = (
            await _validate_content_for_persistence(db, artifact_type, content) if validate_content else content
        )
        normalized_state = normalize_artifact_state(artifact_type, state if state is not None else {})
        artifact = _new_artifact_data(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=normalized_content,
            created_by_part_id=created_by_part_id,
            artifact_id=artifact_id,
            state=normalized_state,
        )
        if write_context:
            system_events = await _build_artifact_summary_events(db, artifact, normalized_content, normalized_state)
            return await db.create_artifact_with_system_events(
                artifact,
                system_events,
                review_marker_projection=await ArtifactService._build_review_marker_projection(
                    db,
                    artifact_type,
                    allow_missing_resolved=True,
                ),
            )
        return await db.create_artifact(
            artifact,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                artifact_type,
                allow_missing_resolved=True,
            ),
        )

    @staticmethod
    async def get_artifact(artifact_id: str) -> ArtifactData | None:
        """Get an artifact by ID."""
        db = await get_database()
        return await db.get_artifact(artifact_id)

    @staticmethod
    async def get_artifacts_by_conversation(conversation_id: str) -> list[ArtifactData]:
        """Get all artifacts for a conversation."""
        db = await get_database()
        return await db.get_artifacts_by_conversation(conversation_id)

    @staticmethod
    async def produced_artifacts_for_run(
        conversation_id: str,
        run_call_ids: Sequence[str],
    ) -> list[dict[str, Any]]:
        """Compact descriptors of the non-internal artifacts produced by a run.

        An artifact belongs to the run when its ``created_by_part_id`` or
        ``updated_by_part_id`` was stamped by one of the run's agent calls (see
        ``artifact_creator_part_id``), so draft→judge→revise within one run
        surfaces each step's distinct artifact. Internal types (for example
        ``approval_request``) are excluded.

        Each entry is ``{artifact_id, artifact_type, title?}`` — the shape the
        downstream journey agent node forwards by reference.
        """
        creator_part_ids = sorted({artifact_creator_part_id(call_id) for call_id in run_call_ids if call_id})
        if not creator_part_ids:
            return []
        db = await get_database()
        artifacts = await db.get_artifacts_by_creator_part_ids(
            conversation_id,
            creator_part_ids,
            exclude_artifact_types=tuple(INTERNAL_ARTIFACT_TYPES),
        )
        descriptors: list[dict[str, Any]] = []
        for artifact in artifacts:
            descriptor: dict[str, Any] = {
                "artifact_id": artifact.id,
                "artifact_type": artifact.artifact_type,
            }
            title = artifact_title(artifact.content)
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
        return await db.get_artifacts_by_type(artifact_type, conversation_id=conversation_id)

    @staticmethod
    async def list_artifacts_for_user(
        user_id: str,
        *,
        artifact_type: str | None = None,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ArtifactData], int]:
        """List artifacts in conversations accessible to ``user_id``."""
        db = await get_database()
        excluded = tuple(INTERNAL_ARTIFACT_TYPES)
        artifacts, total = await asyncio.gather(
            db.list_artifacts_for_user(
                user_id,
                artifact_type=artifact_type,
                state=state,
                exclude_artifact_types=excluded,
                limit=limit,
                offset=offset,
            ),
            db.count_artifacts_for_user(
                user_id,
                artifact_type=artifact_type,
                state=state,
                exclude_artifact_types=excluded,
            ),
        )
        return artifacts, total

    @staticmethod
    async def delete_artifact(artifact_id: str) -> bool:
        """Hard-delete an artifact instance."""
        db = await get_database()
        return await db.delete_artifact(artifact_id)

    @staticmethod
    async def update_artifact_state(
        artifact_id: str,
        state: dict[str, Any],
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
        current = await db.get_artifact(artifact_id)
        if current is None:
            return None
        return await db.update_artifact_state(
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
        state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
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
        state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
    ) -> tuple[ArtifactData | None, list[dict[str, Any]]]:
        """Merge backend action state and return the exact derived action events recorded."""
        result, action_events, _marker = await ArtifactService._update_state_with_events_core_and_action_events(
            artifact_id,
            lambda db, event_builder, marker_projection: db.update_artifact_state_and_system_events(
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
        state: dict[str, Any],
        expected_state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        expected_content: dict[str, Any] | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Merge backend action state and record derived action events when current state matches."""
        (
            artifact,
            previous_state,
            matched,
            _action_events,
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
        state: dict[str, Any],
        expected_state: dict[str, Any],
        system_events: Sequence[dict[str, Any]] = (),
        *,
        expected_content: dict[str, Any] | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool, list[dict[str, Any]]]:
        """Conditionally merge backend action state and return the exact action events recorded."""
        result, action_events, _marker = await ArtifactService._update_state_with_events_core_and_action_events(
            artifact_id,
            lambda db, event_builder, marker_projection: db.update_artifact_state_and_system_events_if_matches(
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
        return artifact, previous_state, matched, action_events

    @staticmethod
    async def update_artifact_state_if_matches(
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
        *,
        expected_content: dict[str, Any] | None = None,
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Update artifact state only when selected current state values match."""
        db = await get_database()
        current = await db.get_artifact(artifact_id)
        if current is None:
            return None, {}, False
        artifact, previous, updated = await db.update_artifact_state_if_matches(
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
        state: dict[str, Any],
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
        state: dict[str, Any],
        user_id: str,
    ) -> tuple[ArtifactData | None, list[dict[str, Any]], ConversationMarkerData | None]:
        """Update state and return its action events and review-marker projection."""
        db = await get_database()
        artifact = await db.get_artifact(artifact_id)
        if not artifact:
            return None, [], None
        if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
            return None, [], None

        has_access = await db.verify_conversation_access(
            artifact.conversation_id,
            user_id,
            required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
        )
        if not has_access:
            return None, [], None

        _reject_server_managed_user_state(artifact.artifact_type, state)

        result, action_events, marker = await ArtifactService._update_state_with_events_core_and_action_events(
            artifact_id,
            lambda db, event_builder, marker_projection: db.update_artifact_state_and_system_events(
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
        content: dict[str, Any],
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
        current = await db.get_artifact(artifact_id)
        if current is None:
            return None
        if validate_content:
            content = await _validate_content_for_persistence(db, current.artifact_type, content)
        return await db.update_artifact_content(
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
        content_delta: dict[str, Any],
        updated_by_part_id: str,
        base_content: dict[str, Any] | None = None,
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
        current = await db.get_artifact(artifact_id)
        if current is None:
            return None
        return await db.update_artifact_content(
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
        content: dict[str, Any],
        state: dict[str, Any],
        updated_by_part_id: str,
        *,
        validate_content: bool = True,
        write_context: bool = True,
    ) -> ArtifactData | None:
        """Replace content, merge state, and persist summary context atomically."""
        db = await get_database()
        current = await db.get_artifact(artifact_id)
        if current is None:
            return None

        normalized_content = (
            await _validate_content_for_persistence(db, current.artifact_type, content) if validate_content else content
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

        artifact = await db.update_artifact_content_state_with_system_events(
            artifact_id,
            normalized_content,
            state,
            updated_by_part_id,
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
                "description": request.description,
                "user_id": request.user_id,
                "agent_name": request.agent_name,
                "call_id": request.call_id,
                "session_id": request.session_id,
                "timestamp": iso_or_none(request.timestamp, assume_utc=True),
                "timeout_seconds": request.timeout_seconds,
                "expires_at": iso_or_none(request.expires_at, assume_utc=True),
            },
            state={
                "status": request.status.value,
                "updated_at": iso_or_none(datetime.now(timezone.utc), assume_utc=True),
            },
        )

    @staticmethod
    def approval_request_from_artifact(artifact: ArtifactData) -> ApprovalRequest:
        """Convert an approval artifact back into the runtime approval request model."""
        if artifact.artifact_type != APPROVAL_ARTIFACT_TYPE:
            raise ValueError(f"Artifact {artifact.id} is not an approval artifact")
        content = artifact.content if isinstance(artifact.content, dict) else {}
        state = artifact.state if isinstance(artifact.state, dict) else {}
        status_value = state.get("status", ApprovalStatus.PENDING.value)
        expires_at = state.get("expires_at") or content.get("expires_at")
        return ApprovalRequest(
            id=artifact.id,
            tool_id=str(content["tool_id"]),
            tool_name=str(content["tool_name"]),
            arguments=dict(content["arguments"]),
            description=content.get("description"),
            status=ApprovalStatus(status_value),
            conversation_id=artifact.conversation_id,
            user_id=content.get("user_id"),
            agent_name=content.get("agent_name"),
            call_id=content.get("call_id"),
            session_id=content.get("session_id"),
            timestamp=content.get("timestamp"),
            timeout_seconds=int(content.get("timeout_seconds", 300)),
            expires_at=expires_at,
            escalated=bool(state.get("escalated", False)),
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
        requests: list[ApprovalRequest] = []
        malformed: list[dict[str, str]] = []
        for artifact in artifacts:
            try:
                requests.append(ArtifactService.approval_request_from_artifact(artifact))
            except (KeyError, TypeError, ValueError) as exc:
                malformed.append(
                    {
                        "artifact_id": artifact.id,
                        "conversation_id": artifact.conversation_id,
                        "reason": type(exc).__name__,
                    }
                )
        if malformed:
            logger.warning(
                "Skipped malformed approval artifacts",
                event="approval_artifact_malformed",
                data={
                    "count": len(malformed),
                    "artifacts": malformed[:10],
                },
            )
        return requests

    @staticmethod
    async def update_approval_artifact_state(
        approval_id: str,
        state: dict[str, Any],
    ) -> ArtifactData | None:
        """Update mutable approval lifecycle state."""
        return await ArtifactService.update_artifact_state(
            approval_id,
            {
                **state,
                "updated_at": iso_or_none(datetime.now(timezone.utc), assume_utc=True),
            },
        )

    @staticmethod
    async def update_artifact_content_for_user(
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        user_id: str,
        expected_version: int | None = None,
    ) -> ArtifactData | None:
        """Update artifact content only when artifact is accessible to user.

        Returns None when the artifact does not exist or is not accessible.
        """
        db = await get_database()
        artifact = await db.get_artifact(artifact_id)
        if not artifact:
            return None
        if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
            return None

        has_access = await db.verify_conversation_access(
            artifact.conversation_id,
            user_id,
            required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
        )
        if not has_access:
            return None

        current_content = artifact.content if isinstance(artifact.content, dict) else {}
        current_state = artifact.state if isinstance(artifact.state, dict) else {}
        safe_content = _preserve_server_managed_content(
            artifact.artifact_type,
            current_content,
            content,
            current_state,
        )
        normalized_content = await _validate_content_for_persistence(db, artifact.artifact_type, safe_content)
        server_managed_content_keys = tuple(
            _SERVER_MANAGED_CONTENT_KEYS_BY_TYPE.get(artifact.artifact_type, frozenset())
        )
        spec, summarizer = await _load_artifact_context_spec(db, artifact.artifact_type)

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

        artifact = await db.update_artifact_content_with_system_events(
            artifact_id,
            normalized_content,
            updated_by_part_id,
            preserve_content_keys=server_managed_content_keys,
            system_event_builder=_build_locked_system_events,
            expected_version=expected_version,
            review_marker_projection=await ArtifactService._build_review_marker_projection(
                db,
                artifact.artifact_type,
            ),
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
        from tools.internal import plan_update
        from tools.internal.plan_contract import PLAN_ARTIFACT_TYPE

        db = await get_database()
        artifact = await db.get_artifact(artifact_id)
        if not artifact:
            return None
        has_access = await db.verify_conversation_access(
            artifact.conversation_id,
            user_id,
            required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
        )
        if not has_access:
            return None
        if artifact.artifact_type != PLAN_ARTIFACT_TYPE:
            raise plan_update.UserPlanOpError(f"Step ops are only supported for {PLAN_ARTIFACT_TYPE} artifacts")
        for update in updates:
            if update.operation not in plan_update.USER_PLAN_OPERATIONS:
                raise plan_update.UserPlanOpError(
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
            result = await plan_update.apply_plan_step_updates(
                artifact=artifact,
                updates=list(updates),
                persist=_persist,
            )
        except plan_update.PlanArtifactMissingError:
            return None
        except ToolError as exc:
            raise plan_update.UserPlanOpError(exc.message) from exc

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

        from framework.services.artifact_review_markers import build_review_marker_projection

        return await build_review_marker_projection(
            db,
            artifact_type,
            allow_missing_resolved=allow_missing_resolved,
        )
