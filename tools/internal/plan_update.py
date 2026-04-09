"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
This enables the creation of living, dynamic plans that can evolve during conversations.
"""

from collections.abc import AsyncGenerator
from typing import Any, Literal

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import PlanOperation
from framework.services.artifact_service import ArtifactService

logger = get_logger()

_PLAN_ARTIFACT_TYPE = "draft_plan"


@tool(
    agent=MAIN_AGENT_NAME,
    label="Update Plan",
    tags=["planning", "update"],
    group="Plan Management",
    icon="pencil_square",
    description=(
        "Modify existing plans using the exact plan_uuid from planning (not artifact_id); "
        "add/remove/edit steps and update status over time"
    ),
)
async def update_plan(
    plan_uuid: str,
    operation: PlanOperation | Literal["start_step"],
    step_id: str | None = None,
    step_content: str | None = None,
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """
    Update an existing plan with dynamic modifications.

    This tool enables living plans that evolve during conversation. Use it when:
    - New requirements emerge that need additional steps
    - Step details need clarification or updating
    - Steps become redundant or unnecessary
    - Individual steps are completed and need marking

    Args:
        plan_uuid: REQUIRED. Use the exact `plan_uuid` returned by the `planning`
            tool result for this conversation. Do NOT use `artifact_id` (for example
            `art_xxx`) and do NOT use partial IDs.
        operation: Operation type:
            - "add_step": Add new step to plan
            - "update_step": Modify existing step content
            - "remove_step": Delete unnecessary step
            - "start_step": Mark a step as actively in progress
            - "complete_step": Mark step as finished
        step_id: Target step ID in `step_n` format (e.g. `step_1`).
            Required for update_step, remove_step, start_step, and complete_step.
        step_content: New step content (required for add_step, update_step)

    Returns:
        Dict containing updated plan with all current steps and metadata

    Examples:
        # Add a new step for additional requirements
        update_plan(
            "0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5",
            "add_step",
            step_content="Verify data quality before processing",
        )

        # Update step with more specific details
        update_plan(
            "0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5",
            "update_step",
            step_id="step_2",
            step_content="Research API documentation and authentication requirements",
        )

        # Mark a step as actively in progress
        update_plan("0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5", "start_step", step_id="step_2")

        # Mark a step as completed
        update_plan("0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5", "complete_step", step_id="step_1")
    """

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

    def _find_step(steps: list[dict[str, Any]], sid: str) -> dict[str, Any]:
        target = next((step for step in steps if step["id"] == sid), None)
        if not target:
            raise ToolError(tool_name="update_plan", message=f"Step {sid} not found in plan")
        return target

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

        if operation == PlanOperation.ADD_STEP.value:
            if not step_content:
                raise ToolError(tool_name="update_plan", message="step_content is required for add_step operation")
            max_id = max(
                (
                    int(sid.split("_", 1)[1])
                    for sid in (step.get("id", "") for step in normalized_steps)
                    if isinstance(sid, str) and sid.startswith("step_") and sid.split("_", 1)[1].isdigit()
                ),
                default=0,
            )
            normalized_steps.append(
                {
                    "id": f"step_{max_id + 1}",
                    "content": step_content.strip(),
                    "status": "pending",
                    "order": len(normalized_steps),
                }
            )

        elif operation == PlanOperation.UPDATE_STEP.value:
            if not step_id or not step_content:
                raise ToolError(
                    tool_name="update_plan",
                    message="step_id and step_content are required for update_step operation",
                )
            _find_step(normalized_steps, step_id)["content"] = step_content.strip()

        elif operation == PlanOperation.REMOVE_STEP.value:
            if not step_id:
                raise ToolError(tool_name="update_plan", message="step_id is required for remove_step operation")
            original_len = len(normalized_steps)
            normalized_steps = [step for step in normalized_steps if step["id"] != step_id]
            if len(normalized_steps) == original_len:
                raise ToolError(tool_name="update_plan", message=f"Step {step_id} not found in plan")
            for idx, step in enumerate(normalized_steps):
                step["order"] = idx

        elif operation == "start_step":
            if not step_id:
                raise ToolError(tool_name="update_plan", message="step_id is required for start_step operation")
            _find_step(normalized_steps, step_id)["status"] = "in_progress"

        elif operation == PlanOperation.COMPLETE_STEP.value:
            if not step_id:
                raise ToolError(tool_name="update_plan", message="step_id is required for complete_step operation")
            _find_step(normalized_steps, step_id)["status"] = "completed"

        else:
            raise ToolError(tool_name="update_plan", message=f"Unknown operation: {operation}")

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
            logger.warning(
                "update_plan optimistic lock conflict (attempt %d/%d): %s",
                attempt + 1,
                _MAX_VERSION_RETRIES,
                e,
            )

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
