"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
Accepts a batch of updates in a single call so the agent can (for example) mark one
step complete and the next step in-progress atomically.
"""

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import Field

from framework import ToolRuntimeContext, tool
from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.plans import (
    PLAN_ARTIFACT_TYPE,
    PlanArtifactMissingError,
    PlanStepNotFoundError,
    PlanUpdates,
    apply_plan_step_updates,
)
from framework.artifacts.progress import artifact_result_delta_payload
from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError
from framework.services.artifact_service import ArtifactService

ArtifactId = Annotated[str, Field(min_length=1, max_length=132, pattern=ARTIFACT_ID_PATTERN.pattern)]


def _validate_artifact_id(artifact_id: Any) -> str:
    if not isinstance(artifact_id, str) or ARTIFACT_ID_PATTERN.fullmatch(artifact_id) is None:
        raise ToolError(
            tool_name="update_plan",
            message="artifact_id must be the sole art_ ID in planning's artifact_ids result",
        )
    return artifact_id


@tool(
    label="Update Plan",
    tags=["planning", "update"],
    group="Plan Management",
    icon="pencil_square",
    description=(
        "Change a plan created by planning, addressed by the sole ID in planning's artifact_ids result. Apply up "
        "to 20 step updates (add_step, update_step, remove_step, move_step, start_step, complete_step) in one "
        "call; they apply in order and all succeed or none do. Steps are addressed by their step_N ids. Mark a "
        "step in progress when you start it and complete when it is done, in the same call when moving on. "
        "Returns the updated plan with all current steps. Errors: the plan or a step_id is not found; new_index "
        "is outside the valid positions (the error states the range)."
    ),
    show_in_timeline=False,
    required_artifacts=(PLAN_ARTIFACT_TYPE,),
)
async def update_plan(
    artifact_id: ArtifactId,
    updates: PlanUpdates,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """
    Update an existing plan with one or more modifications in a single call.

    This tool enables living plans that evolve during conversation. Batch
    multiple operations to keep plan status current without extra round-trips.

    Args:
        artifact_id: REQUIRED. The sole `art_…` ID in the `artifact_ids` array returned by
            the `planning` tool result for this plan.
        updates: List of step updates to apply atomically. Each update has:
            - operation: "add_step", "update_step", "remove_step", "move_step",
              "start_step", or "complete_step"
            - step_id: Target step ID in `step_n` format
            - step_content: New step text
            - new_index: 0-based target position. For add_step it inserts at that position;
              omit to append; valid positions are 0 to the current step count. For move_step it
              is required and places the step at that index in the list AFTER removal; valid
              positions are 0 to the step count minus one. Any other value is rejected. Step ids
              and statuses are preserved.

    Returns:
        Dict containing updated plan with all current steps and metadata

    Examples:
        # Complete step 1 and start step 2 in one call
        update_plan(
            "art_dc9698281377",
            updates=[
                {"operation": "complete_step", "step_id": "step_1"},
                {"operation": "start_step", "step_id": "step_2"},
            ],
        )

        # Append a new step, or insert one at the front
        update_plan(
            "art_dc9698281377",
            updates=[
                {"operation": "add_step", "step_content": "Verify data quality"},
                {"operation": "add_step", "step_content": "Confirm access", "new_index": 0},
            ],
        )

        # Move an existing step to the second position (preserves its id and status)
        update_plan(
            "art_dc9698281377",
            updates=[{"operation": "move_step", "step_id": "step_4", "new_index": 1}],
        )
    """

    artifact_id = _validate_artifact_id(artifact_id)

    conversation_id = runtime.conversation.conversation_id
    if not conversation_id:
        raise ToolError(tool_name="update_plan", message="update_plan requires conversation_id")

    message_id = runtime.conversation.message_id
    if not message_id:
        raise ToolError(tool_name="update_plan", message="update_plan requires message_id")

    # The artifact id is the plan's only handle: load it directly by primary key.
    plan_artifact = await ArtifactService.get_artifact(artifact_id)
    if (
        not plan_artifact
        or plan_artifact.artifact_type != PLAN_ARTIFACT_TYPE
        or plan_artifact.conversation_id != conversation_id
    ):
        raise ToolError(
            tool_name="update_plan",
            message=f"Plan {artifact_id} not found for conversation {conversation_id}",
        )

    async def _persist(target_id: str, updated_content: dict[str, Any], expected_version: int) -> ArtifactData | None:
        return await ArtifactService.update_artifact_content(
            artifact_id=target_id,
            content=updated_content,
            updated_by_part_id=message_id,
            expected_version=expected_version,
        )

    try:
        result = await apply_plan_step_updates(
            artifact=plan_artifact, updates=updates, persist=_persist, reload_artifact=ArtifactService.get_artifact
        )
    except (PlanStepNotFoundError, PlanArtifactMissingError, OptimisticLockError) as e:
        raise ToolError(tool_name="update_plan", message=str(e)) from e

    yield artifact_result_delta_payload(
        artifact=result.updated_artifact,
        artifact_id=artifact_id,
        artifact_type=PLAN_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        content=result.updated_content,
    )

    yield {
        "artifact_ids": [artifact_id],
        "version": result.updated_content["version"],
        "steps": result.next_steps,
    }
