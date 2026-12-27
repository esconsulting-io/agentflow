"""
Artifact service for managing interactive UI component artifacts.

Artifacts are first-class, backend-managed entities representing interactive
UI components (email drafts, meeting schedulers, etc.) with structured content
and user interaction state.
"""

from datetime import datetime, timezone
from typing import Any, Literal, overload

from agentflow_core.approval_config import validate_approval_timeout_seconds
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.artifacts.custom_renderer import CUSTOM_ARTIFACT_DRAFT_TYPE
from agentflow_core.artifacts.defaults import (
    artifact_server_managed_state_keys,
)
from agentflow_core.artifacts.html_charts import HTML_CHART_RENDERER_VERSION, html_chart_source_hash
from agentflow_core.artifacts.specs import (
    ArtifactStateValidationError,
    artifact_tool_action_managed_state_keys,
)
from agentflow_core.artifacts.type_names import APPROVAL_ARTIFACT_TYPE
from agentflow_core.artifacts.writer import ARTIFACT_CREATOR_PART_PREFIX, ArtifactWriter, _content_write_target
from agentflow_core.database.approval_artifact_store import list_pending_approval_artifacts
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import (
    ApprovalArtifactPersistenceProjection,
    ArtifactContentConflict,
    ArtifactData,
    ConversationMarkerData,
    PendingApprovalPosition,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from agentflow_core.models.approval_models import (
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStatus,
    ApprovalTimelineState,
    PendingApprovalPage,
    parse_approval_datetime,
)
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_exact_str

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


ARTIFACT_WRITE_ACCESS_LEVEL = "editor"
_SERVER_MANAGED_STATE_KEYS = frozenset(
    {
        "display_mode",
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


def _reject_server_managed_user_state(artifact_type: str, state: dict[str, Any]) -> None:
    managed_keys = (
        _SERVER_MANAGED_STATE_KEYS
        | artifact_server_managed_state_keys(artifact_type)
        | artifact_tool_action_managed_state_keys(artifact_type)
    )
    forbidden = sorted(managed_keys.intersection(state))
    if forbidden:
        raise ArtifactStatePermissionError(artifact_type, forbidden)


def artifact_creator_part_id(call_id: str) -> str:
    """The ``created_by_part_id`` / ``updated_by_part_id`` stamped for an agent ``call_id``.

    The streaming pipeline records the producing agent turn on each artifact
    under this derived id so rejected or superseded turns can find their rows.
    """
    return f"{ARTIFACT_CREATOR_PART_PREFIX}{call_id}"


class ArtifactService(ArtifactWriter):
    """Apply user state permissions and manage approval artifacts."""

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

        if artifact.artifact_type == CUSTOM_ARTIFACT_DRAFT_TYPE and "discarded" in state:
            if state.get("discarded") is not True or len(state) != 1 or artifact.state.get("saved"):
                raise ArtifactContentConflict("Only an open artifact draft can be discarded.")
            (
                updated,
                _,
                matched,
                events,
                marker,
            ) = await ArtifactService.update_artifact_state_and_record_action_events_if_matches_with_events(
                artifact_id,
                {"discarded": True, "discarded_at": datetime.now(timezone.utc).isoformat()},
                {"saved": artifact.state.get("saved"), "discarded": artifact.state.get("discarded")},
                expected_content=artifact.content,
            )
            if not matched:
                raise ArtifactContentConflict("The artifact draft changed before discard.")
            return updated, events, marker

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
