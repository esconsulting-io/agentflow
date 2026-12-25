"""Tools for waiting on a user's response to an artifact during goal mode."""

from __future__ import annotations

import hashlib
from typing import Annotated, Any

from pydantic import Field

from agentflow_core import ToolRuntimeContext
from agentflow_core.artifacts import get_artifact
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bundled.tools.goals._tool_helpers import _runtime_id, _tool_error
from agentflow_core.database.connection import get_database
from agentflow_core.decorators.tool import tool
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.models import SUMMARY_MAX_CHARS, GoalCheckpoint
from agentflow_core.tools.artifact_action_input import save_action_input

_TOOL_NAME = "wait_for_artifact_response"
_OPEN_TOOL_STATUSES = frozenset({"in_progress", "waiting"})
_MAX_ID_CHARS = 255

ArtifactId = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=_MAX_ID_CHARS,
        description="Artifact id the user should review, approve, edit, send, schedule, or otherwise respond to.",
    ),
]
ArtifactType = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=_MAX_ID_CHARS,
        description=(
            "Optional artifact type to resolve when artifact_id is not known. "
            "The latest matching artifact in the current conversation is used."
        ),
    ),
]
ArtifactResponseSummary = Annotated[
    str,
    Field(
        min_length=1,
        max_length=SUMMARY_MAX_CHARS,
        description=(
            "User-visible description of what response is needed, such as "
            "'Review the email draft and send it or reply with edits'."
        ),
    ),
]


def _optional_runtime_id(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    return _runtime_id(value, field_name, _TOOL_NAME)


def _idempotency_key(*, goal_id: str, call_id: str) -> str:
    digest = hashlib.sha256(f"{goal_id}|{call_id}".encode()).hexdigest()
    return f"goal_artifact_response:{digest[:32]}"


async def _resolve_artifact(*, conversation_id: str, artifact_id: str | None, artifact_type: str | None) -> Any:
    if artifact_id is not None:
        artifact = await ArtifactService.get_artifact(artifact_id)
        if artifact is None or artifact.conversation_id != conversation_id:
            raise _tool_error(
                _TOOL_NAME,
                f"Artifact {artifact_id!r} was not found in this conversation. Pass content for a new review.",
            )
        return artifact

    if artifact_type is None:
        raise _tool_error(_TOOL_NAME, "artifact_id or artifact_type is required")
    artifacts = [
        artifact
        for artifact in await ArtifactService.get_artifacts_by_conversation(conversation_id)
        if artifact.artifact_type == artifact_type
        and not ArtifactService.is_internal_artifact_type(artifact.artifact_type)
    ]
    if not artifacts:
        raise _tool_error(
            _TOOL_NAME,
            f"No artifact of type {artifact_type!r} was found in this conversation. Pass content for a new review.",
        )
    return max(artifacts, key=_artifact_sort_key)


def _artifact_sort_key(artifact: Any) -> tuple[str, str, str]:
    return (
        str(getattr(artifact, "updated_at", "") or ""),
        str(getattr(artifact, "created_at", "") or ""),
        str(getattr(artifact, "id", "") or ""),
    )


@tool(
    name=_TOOL_NAME,
    label="Wait For Artifact Response",
    description=(
        "Put the active goal into waiting while the user responds to an artifact in this conversation. "
        "For a new review, pass the complete draft XML in content. For an existing review, pass artifact_id. "
        "Present the returned artifact_ids reference once. "
        "Use artifact_type only to resolve an artifact that already exists. "
        "Do not use this for external real-world waits; use delay, wait_until, or wait_for_any for those."
    ),
    tags=["goal", "artifact", "review"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
    progress_updates=(("waiting_for_artifact_response", "Waiting for artifact response..."),),
)
async def wait_for_artifact_response(
    summary: ArtifactResponseSummary,
    artifact_id: ArtifactId = None,
    artifact_type: ArtifactType = None,
    content: Annotated[
        str | None,
        Field(
            min_length=1,
            description="Complete XML of a new draft requiring review. Omit when using an existing artifact.",
        ),
    ] = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Ask the user for an artifact decision before the active goal continues."""
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", _TOOL_NAME)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", _TOOL_NAME)

    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(_TOOL_NAME, "wait_for_artifact_response requires an active goal in this conversation")
    if snapshot.goal.status not in _OPEN_TOOL_STATUSES:
        raise _tool_error(
            _TOOL_NAME, f"Cannot wait for an artifact response while the active goal is {snapshot.goal.status!r}"
        )

    if content is not None:
        if artifact_id is not None or artifact_type is not None:
            raise _tool_error(_TOOL_NAME, "Pass content alone for a new review.")
        if snapshot.goal.status == "waiting" and "waiting_on_artifact" in snapshot.goal.extra_metadata:
            raise _tool_error(_TOOL_NAME, "A draft is already awaiting review. Use the pending artifact reference.")
        artifact = await save_action_input(content, runtime=runtime, tool_name=_TOOL_NAME)
    else:
        artifact_id_value = _optional_runtime_id(artifact_id, "artifact_id")
        artifact_type_value = _optional_runtime_id(artifact_type, "artifact_type")
        artifact = await _resolve_artifact(
            conversation_id=conversation_id,
            artifact_id=artifact_id_value,
            artifact_type=artifact_type_value,
        )
        if ArtifactService.is_internal_artifact_type(artifact.artifact_type):
            raise _tool_error(_TOOL_NAME, f"Artifact {artifact.id!r} cannot be used as a goal response point")
        spec = await get_artifact(await get_database(), artifact.artifact_type, include_unavailable=True)
        if spec is None or not spec.requires_review:
            raise _tool_error(
                _TOOL_NAME,
                f"Artifact type {artifact.artifact_type!r} has no user review, so no response to it will ever arrive. "
                "Do not wait on it: create a draft of a type that requires review, or choose another next step.",
            )

    result = await GoalService.record_checkpoint(
        snapshot.goal.id,
        GoalCheckpoint(
            expected_version=snapshot.goal.version,
            outcome="ask_user",
            actor_type="agent",
            actor_id=_TOOL_NAME,
            summary=summary,
            status_message=summary,
            attention_marker_kind="needs_review",
            source_event_id=f"artifact:{artifact.id}",
            idempotency_key=_idempotency_key(goal_id=snapshot.goal.id, call_id=call_id),
            metadata={
                "waiting_on_artifact": {
                    "artifact_id": artifact.id,
                    "artifact_type": artifact.artifact_type,
                    "goal_version": snapshot.goal.version + 1,
                    "summary": summary,
                }
            },
        ),
    )
    return {
        "status": "waiting",
        "goal_id": result.goal.id,
        "goal_version": result.goal.version,
        "artifact_ids": [artifact.id],
        "artifact_type": artifact.artifact_type,
        "summary": summary,
    }
