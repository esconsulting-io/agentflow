"""Goal-mode tool for persisting a review artifact before arming its wait."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework import ToolRuntimeContext
from framework.artifacts import list_artifacts
from framework.artifacts.specs import ARTIFACT_TYPE_MAX_LENGTH, ARTIFACT_TYPE_PATTERN
from framework.context.tool_context import get_runtime_artifact_types
from framework.database.connection import get_database
from framework.decorators.tool import tool
from framework.services.artifact_service import ArtifactService, artifact_creator_part_id
from framework.services.goal_service import GoalService
from tools.goals._tool_helpers import _runtime_id, _tool_error

_TOOL_NAME = "create_artifact_for_review"
_OPEN_TOOL_STATUSES = frozenset({"in_progress", "waiting"})

ArtifactType = Annotated[
    str,
    Field(
        min_length=1,
        max_length=ARTIFACT_TYPE_MAX_LENGTH,
        pattern=ARTIFACT_TYPE_PATTERN.pattern,
        description="Reviewable artifact type from this agent's available artifact catalog.",
    ),
]
ArtifactContent = Annotated[
    dict[str, Any],
    Field(description="Complete content matching the artifact type's loaded schema."),
]


@tool(
    name=_TOOL_NAME,
    label="Create Artifact For Review",
    description=(
        "Persist a complete artifact that the user must review during an active goal. "
        "Load the artifact spec first, pass its exact content shape, then use the returned artifact id in "
        'wait_for_artifact_response and present the same id with <artifact ref="..." />.'
    ),
    tags=["goal", "artifact", "review"],
    group="Goals",
    icon="agentic-playbook",
    runtime_visibility="goal_mode",
)
async def create_artifact_for_review(
    artifact_type: ArtifactType,
    content: ArtifactContent,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Persist one complete, assigned artifact whose catalog contract requires review."""
    conversation_id = _runtime_id(runtime.conversation.conversation_id, "conversation_id", _TOOL_NAME)
    call_id = _runtime_id(runtime.execution.call_id, "call_id", _TOOL_NAME)
    agent_id = _runtime_id(runtime.identity.agent_id, "agent_id", _TOOL_NAME)

    snapshot = await GoalService.get_active_goal(conversation_id)
    if snapshot is None:
        raise _tool_error(_TOOL_NAME, "create_artifact_for_review requires an active goal in this conversation")
    if snapshot.goal.status not in _OPEN_TOOL_STATUSES:
        raise _tool_error(
            _TOOL_NAME,
            f"Cannot create a review artifact while the active goal is {snapshot.goal.status!r}",
        )

    db = await get_database()
    artifact_scope = list(runtime.resources.artifacts) if runtime.resources.artifacts is not None else None
    spec = next(
        (
            artifact
            for artifact in await list_artifacts(db=db, agent_id=agent_id, scope=artifact_scope)
            if artifact.name == artifact_type
        ),
        None,
    )
    runtime_artifact_types = get_runtime_artifact_types()
    if runtime_artifact_types is None:
        raise _tool_error(_TOOL_NAME, "create_artifact_for_review requires a resolved runtime artifact catalog")
    if spec is None or artifact_type not in runtime_artifact_types:
        raise _tool_error(_TOOL_NAME, f"Artifact type {artifact_type!r} is not assigned to this agent for this run")
    if not spec.requires_review:
        raise _tool_error(_TOOL_NAME, f"Artifact type {artifact_type!r} does not require user review")

    artifact = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=content,
        created_by_part_id=artifact_creator_part_id(call_id),
    )
    return {
        "artifact_ids": [artifact.id],
        "artifact_type": artifact.artifact_type,
    }
