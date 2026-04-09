"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
Accepts a batch of updates in a single call so the agent can (for example) mark one
step complete and the next step in-progress atomically.
"""

from collections.abc import AsyncGenerator
from typing import Any

from pydantic import BaseModel

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import PlanOperation
from framework.services.artifact_service import ArtifactService

logger = get_logger()

_PLAN_ARTIFACT_TYPE = "draft_plan"


class StepUpdate(BaseModel):
    """A single step update operation within a batch."""

    operation: PlanOperation
    step_id: str | None = None
    step_content: str | None = None


def _find_step(steps: list[dict[str, Any]], sid: str) -> dict[str, Any]:
    target = next((step for step in steps if step["id"] == sid), None)
    if not target:
        raise ToolError(tool_name="update_plan", message=f"Step {sid} not found in plan")
    return target


def _apply_update(steps: list[dict[str, Any]], update: dict[str, Any]) -> list[dict[str, Any]]:
    """Apply a single update operation to the steps list. Returns the (possibly new) list."""
    op = update["operation"]
    step_id = update.get("step_id")
    step_content = update.get("step_content")

    if op == PlanOperation.ADD_STEP:
        if not step_content:
            raise ToolError(tool_name="update_plan", message="step_content is required for add_step operation")
        max_id = max(
            (
                int(sid.split("_", 1)[1])
                for sid in (step.get("id", "") for step in steps)
                if isinstance(sid, str) and sid.startswith("step_") and sid.split("_", 1)[1].isdigit()
            ),
            default=0,
        )
        steps.append(
            {
                "id": f"step_{max_id + 1}",
                "content": step_content.strip(),
                "status": "pending",
                "order": len(steps),
            }
        )

    elif op == PlanOperation.UPDATE_STEP:
        if not step_id or not step_content:
            raise ToolError(
                tool_name="update_plan",
                message="step_id and step_content are required for update_step operation",
            )
        _find_step(steps, step_id)["content"] = step_content.strip()

    elif op == PlanOperation.REMOVE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for remove_step operation")
        original_len = len(steps)
        steps = [step for step in steps if step["id"] != step_id]
        if len(steps) == original_len:
            raise ToolError(tool_name="update_plan", message=f"Step {step_id} not found in plan")
        for idx, step in enumerate(steps):
            step["order"] = idx

    elif op == PlanOperation.START_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for start_step operation")
        _find_step(steps, step_id)["status"] = "in_progress"

    elif op == PlanOperation.COMPLETE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for complete_step operation")
        _find_step(steps, step_id)["status"] = "completed"

    else:
        raise ToolError(tool_name="update_plan", message=f"Unknown operation: {op}")

    return steps


@tool(
    agent=MAIN_AGENT_NAME,
    label="Update Plan",
    tags=["planning", "update"],
    group="Plan Management",
    icon="pencil_square",
    description=(
        "Modify existing plans using the exact plan_uuid from planning (not artifact_id). "
        "Accepts a batch of updates (add/remove/edit/start/complete steps) in one call."
    ),
    show_in_timeline=False,
)
async def update_plan(
    plan_uuid: str,
    updates: list[StepUpdate],
    **kwargs,
) -> AsyncGenerator[Any, None]:
    """
    Update an existing plan with one or more modifications in a single call.

    This tool enables living plans that evolve during conversation. Batch
    multiple operations to keep plan status current without extra round-trips.

    Args:
        plan_uuid: REQUIRED. Use the exact `plan_uuid` returned by the `planning`
            tool result for this conversation. Do NOT use `artifact_id`.
        updates: List of step updates to apply atomically. Each update has:
            - operation: "add_step", "update_step", "remove_step", "start_step", or "complete_step"
            - step_id: Target step ID in `step_n` format (required for all except add_step)
            - step_content: New step text (required for add_step and update_step)

    Returns:
        Dict containing updated plan with all current steps and metadata

    Examples:
        # Complete step 1 and start step 2 in one call
        update_plan(
            "0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5",
            updates=[
                {"operation": "complete_step", "step_id": "step_1"},
                {"operation": "start_step", "step_id": "step_2"},
            ],
        )

        # Add a new step
        update_plan(
            "0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5",
            updates=[{"operation": "add_step", "step_content": "Verify data quality"}],
        )
    """

    if not updates:
        raise ToolError(tool_name="update_plan", message="updates list must not be empty")

    conversation_id = kwargs.get("conversation_id")
    if not conversation_id:
        raise ToolError(tool_name="update_plan", message="update_plan requires conversation_id")

    message_id = kwargs.get("message_id")
    if not message_id:
        raise ToolError(tool_name="update_plan", message="update_plan requires message_id")

    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    plan_artifact = next(
        (
            artifact
            for artifact in artifacts
            if artifact.artifact_type == _PLAN_ARTIFACT_TYPE
            and isinstance(artifact.content, dict)
            and artifact.content.get("plan_uuid") == plan_uuid
        ),
        None,
    )
    if not plan_artifact:
        raise ToolError(
            tool_name="update_plan",
            message=f"Plan with UUID {plan_uuid} not found for conversation {conversation_id}",
        )

    artifact_id = plan_artifact.artifact_id

    _MAX_VERSION_RETRIES = 3
    updated_artifact = None
    for attempt in range(_MAX_VERSION_RETRIES + 1):
        if attempt > 0:
            plan_artifact = await ArtifactService.get_artifact(artifact_id)
            if not plan_artifact:
                raise ToolError(
                    tool_name="update_plan",
                    message=f"Plan artifact {artifact_id} disappeared during retry",
                )

        content = plan_artifact.content if isinstance(plan_artifact.content, dict) else {}
        version = int(content.get("version", 1))
        steps = content.get("steps", [])
        if not isinstance(steps, list):
            raise ToolError(
                tool_name="update_plan",
                message=f"Plan artifact {artifact_id} has invalid steps payload",
            )

        normalized_steps: list[dict[str, Any]] = []
        for idx, raw_step in enumerate(steps):
            if isinstance(raw_step, dict):
                raw_id = str(raw_step.get("id", "")).strip()
                normalized_id = raw_id if raw_id else f"step_{idx + 1}"
                normalized_steps.append(
                    {
                        "id": normalized_id,
                        "content": str(raw_step.get("content", "")).strip(),
                        "status": str(raw_step.get("status", "pending")),
                        "order": int(raw_step.get("order", idx)),
                    }
                )

        for update in updates:
            normalized_steps = _apply_update(normalized_steps, update)

        next_version = version + 1
        updated_content = {
            **content,
            "plan_uuid": plan_uuid,
            "version": next_version,
            "steps": normalized_steps,
        }

        try:
            updated_artifact = await ArtifactService.update_artifact_content(
                artifact_id=artifact_id,
                content=updated_content,
                updated_by_part_id=message_id,
                expected_version=version,
            )
            break
        except ValueError as e:
            if attempt == _MAX_VERSION_RETRIES:
                raise ToolError(tool_name="update_plan", message=str(e)) from e
            logger.warning(f"update_plan optimistic lock conflict (attempt {attempt + 1}/{_MAX_VERSION_RETRIES}): {e}")

    if not updated_artifact:
        raise ToolError(
            tool_name="update_plan",
            message=f"Failed to update plan artifact {artifact_id}",
        )

    yield {
        "artifact_id": artifact_id,
        "plan_uuid": plan_uuid,
        "version": next_version,
        "plan_steps": normalized_steps,
    }
