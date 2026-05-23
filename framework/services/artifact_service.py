"""
Artifact service for managing interactive UI component artifacts.

Artifacts are first-class, backend-managed entities representing interactive
UI components (email drafts, meeting schedulers, etc.) with structured content
and user interaction state.
"""

from datetime import datetime, timezone
from typing import Any
import uuid

from framework.artifacts.html_safety import HtmlValidationError, validate_html_canvas_document
from framework.artifacts.specs import ArtifactContentValidationError, normalize_artifact_content
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalRequest, ApprovalStatus

logger = get_logger()

APPROVAL_ARTIFACT_TYPE = "approval_request"
INTERNAL_ARTIFACT_TYPES = frozenset({APPROVAL_ARTIFACT_TYPE})
ARTIFACT_WRITE_ACCESS_LEVEL = "editor"
_SERVER_MANAGED_STATE_KEYS_BY_TYPE: dict[str, frozenset[str]] = {
    "draft_agent_automation": frozenset({"automation_id", "trigger_id"}),
    "draft_scheduled_task": frozenset({"scheduled_task_uuid"}),
}
_SERVER_MANAGED_CONTENT_KEYS_BY_TYPE: dict[str, frozenset[str]] = {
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
    forbidden = sorted(_SERVER_MANAGED_STATE_KEYS_BY_TYPE.get(artifact_type, frozenset()).intersection(state))
    if forbidden:
        raise ArtifactStatePermissionError(artifact_type, forbidden)


def _preserve_server_managed_content(
    artifact_type: str,
    current_content: dict[str, Any],
    next_content: dict[str, Any],
) -> dict[str, Any]:
    managed_keys = _SERVER_MANAGED_CONTENT_KEYS_BY_TYPE.get(artifact_type, frozenset())
    if not managed_keys:
        return next_content

    incoming_managed = sorted(managed_keys.intersection(next_content))
    changed = [key for key in incoming_managed if next_content.get(key) != current_content.get(key)]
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


def _serialize_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class ArtifactService:
    """Service for managing artifacts and their states."""

    @staticmethod
    def is_internal_artifact_type(artifact_type: str) -> bool:
        return artifact_type in INTERNAL_ARTIFACT_TYPES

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
        now = datetime.now(timezone.utc)
        normalized_content = _normalize_content_for_persistence(artifact_type, content) if validate_content else content
        artifact = ArtifactData(
            id=artifact_id or f"art_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=normalized_content,
            state=state or {},
            created_by_part_id=created_by_part_id,
            updated_by_part_id=None,
            created_at=now,
            updated_at=now,
        )
        db = await get_database()
        created = await db.create_artifact(artifact)
        await ArtifactService._sync_review_marker(created)
        return created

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
    async def get_artifacts_by_type(
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list[ArtifactData]:
        """Get artifacts filtered by type, optionally scoped to a conversation."""
        db = await get_database()
        return await db.get_artifacts_by_type(artifact_type, conversation_id=conversation_id)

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
        artifact = await db.update_artifact_state(artifact_id, state)
        await ArtifactService._sync_review_marker(artifact)
        return artifact

    @staticmethod
    async def update_artifact_state_with_previous(
        artifact_id: str,
        state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        """Update artifact state and return the pre-update state snapshot."""
        db = await get_database()
        artifact, previous = await db.update_artifact_state_with_previous(artifact_id, state)
        await ArtifactService._sync_review_marker(artifact)
        return artifact, previous

    @staticmethod
    async def update_artifact_state_if_matches(
        artifact_id: str,
        state: dict[str, Any],
        expected_state: dict[str, Any],
    ) -> tuple[ArtifactData | None, dict[str, Any], bool]:
        """Update artifact state only when selected current state values match."""
        db = await get_database()
        artifact, previous, updated = await db.update_artifact_state_if_matches(
            artifact_id,
            state,
            expected_state,
        )
        await ArtifactService._sync_review_marker(artifact if updated else None)
        return artifact, previous, updated

    @staticmethod
    async def update_artifact_state_for_user(
        artifact_id: str,
        state: dict[str, Any],
        user_id: str,
    ) -> ArtifactData | None:
        """Update artifact state only when artifact is accessible to user.

        Returns None when the artifact does not exist or is not accessible.
        """
        artifact, _previous_state = await ArtifactService.update_artifact_state_for_user_with_previous(
            artifact_id,
            state,
            user_id,
        )
        return artifact

    @staticmethod
    async def update_artifact_state_for_user_with_previous(
        artifact_id: str,
        state: dict[str, Any],
        user_id: str,
    ) -> tuple[ArtifactData | None, dict[str, Any]]:
        """Update artifact state for an authorized user and return the prior state."""
        db = await get_database()
        artifact = await db.get_artifact(artifact_id)
        if not artifact:
            return None, {}
        if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
            return None, {}

        has_access = await db.verify_conversation_access(
            artifact.conversation_id,
            user_id,
            required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
        )
        if not has_access:
            return None, {}

        _reject_server_managed_user_state(artifact.artifact_type, state)

        artifact, previous = await db.update_artifact_state_with_previous(artifact_id, state)
        await ArtifactService._sync_review_marker(artifact)
        return artifact, previous

    @staticmethod
    async def update_artifact_content(
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        expected_version: int | None = None,
        validate_content: bool = True,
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

        Returns:
            Updated ArtifactData or None if artifact not found

        Raises:
            ValueError: if expected_version doesn't match the stored version
        """
        db = await get_database()
        if validate_content:
            current = await db.get_artifact(artifact_id)
            if current is None:
                return None
            content = _normalize_content_for_persistence(current.artifact_type, content)
        artifact = await db.update_artifact_content(artifact_id, content, updated_by_part_id, expected_version)
        await ArtifactService._sync_review_marker(artifact)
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
                "timestamp": _serialize_datetime(request.timestamp),
                "timeout_seconds": request.timeout_seconds,
                "expires_at": _serialize_datetime(request.expires_at),
            },
            state={
                "status": request.status.value,
                "updated_at": _serialize_datetime(datetime.now(timezone.utc)),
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
            expires_at=content.get("expires_at"),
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
    async def update_approval_artifact_state(
        approval_id: str,
        state: dict[str, Any],
    ) -> ArtifactData | None:
        """Update mutable approval lifecycle state."""
        return await ArtifactService.update_artifact_state(
            approval_id,
            {
                **state,
                "updated_at": _serialize_datetime(datetime.now(timezone.utc)),
            },
        )

    @staticmethod
    async def update_artifact_content_for_user(
        artifact_id: str,
        content: dict[str, Any],
        updated_by_part_id: str,
        user_id: str,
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
        safe_content = _preserve_server_managed_content(artifact.artifact_type, current_content, content)
        normalized_content = _normalize_content_for_persistence(artifact.artifact_type, safe_content)
        artifact = await db.update_artifact_content(artifact_id, normalized_content, updated_by_part_id)
        await ArtifactService._sync_review_marker(artifact)
        return artifact

    @staticmethod
    async def _sync_review_marker(artifact: ArtifactData | None) -> None:
        from framework.services.artifact_review_markers import sync_review_marker_for_artifact

        await sync_review_marker_for_artifact(artifact)

    @staticmethod
    async def get_artifacts_for_context(conversation_id: str) -> list[dict[str, Any]]:
        """Get artifacts with their action timeline for context building.

        This method is used by the context builder to extract artifact actions
        that occurred between messages. It returns artifacts with their states
        and timestamps formatted for injection into the LLM context.

        Args:
            conversation_id: The conversation to get artifacts for

        Returns:
            List of artifact data with action information
        """
        artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)

        result = []
        for artifact in artifacts:
            if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
                continue
            artifact_info = {
                "artifact_id": artifact.id,
                "artifact_type": artifact.artifact_type,
                "content": artifact.content,
                "state": artifact.state,
                "created_at": artifact.created_at,
                "updated_at": artifact.updated_at,
                "actions": [],
            }

            # Extract actions from state (fields ending in _at are timestamps)
            if artifact.state:
                for key, value in artifact.state.items():
                    if key.endswith("_at") and value:
                        # This is a timestamp field, derive action name
                        action_name = key[:-3]  # Remove "_at" suffix
                        artifact_info["actions"].append(
                            {
                                "action": action_name,
                                "timestamp": value,
                                "artifact_id": artifact.id,
                                "artifact_type": artifact.artifact_type,
                            }
                        )

            result.append(artifact_info)

        return result
