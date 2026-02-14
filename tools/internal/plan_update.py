"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
This enables the creation of living, dynamic plans that can evolve during conversations.
"""

from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any, Literal

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import PlanOperation, PlanStep, StepStatus

logger = get_logger()

# Import the plan store from planning tool (shared storage)
from tools.internal.planning import _plan_store


@tool(
    agent=MASTER_AGENT_NAME,
    tags=["planning", "update"],
    group="Plan Management",
    icon="pencil_square",
    description="Modify existing plans: add/remove steps, update content, mark steps complete",
)
async def update_plan(
    plan_uuid: str,
    operation: Literal["add_step", "update_step", "remove_step", "complete_step"],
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
        plan_uuid: The UUID of the plan to update (from original planning response)
        operation: Operation type:
            - "add_step": Add new step to plan
            - "update_step": Modify existing step content
            - "remove_step": Delete unnecessary step
            - "complete_step": Mark step as finished
        step_id: Target step ID (required for update_step, remove_step, complete_step)
        step_content: New step content (required for add_step, update_step)

    Returns:
        Dict containing updated plan with all current steps and metadata

    Examples:
        # Add a new step for additional requirements
        update_plan("uuid-123", "add_step", step_content="Verify data quality before processing")

        # Update step with more specific details
        update_plan("uuid-123", "update_step", step_id="2", step_content="Research API documentation and authentication requirements")

        # Mark a step as completed
        update_plan("uuid-123", "complete_step", step_id="1")
    """

    try:
        # Validate plan exists
        if plan_uuid not in _plan_store:
            yield {"error": f"Plan with UUID {plan_uuid} not found"}
            return

        plan = _plan_store[plan_uuid]

        # Perform the update operation
        if operation == PlanOperation.ADD_STEP.value:
            if not step_content:
                yield {"error": "step_content is required for add_step operation"}
                return

            # Generate new step ID using max existing ID + 1 to avoid collisions after removals
            max_id = max((int(s.id) for s in plan.steps), default=0)
            new_step_id = str(max_id + 1)
            new_step = PlanStep(
                id=new_step_id,
                content=step_content,
                order=len(plan.steps),
                created_at=datetime.now(),
                updated_at=datetime.now(),
            )

            plan.steps.append(new_step)
            plan.update_version()
            logger.debug(f"Added step {new_step_id} to plan {plan_uuid}")

        elif operation == PlanOperation.UPDATE_STEP.value:
            if not step_id or not step_content:
                yield {"error": "step_id and step_content are required for update_step operation"}
                return

            # Find and update the step
            step_found = False
            for step in plan.steps:
                if step.id == step_id:
                    step.content = step_content
                    step.updated_at = datetime.now()
                    step_found = True
                    break

            if not step_found:
                yield {"error": f"Step {step_id} not found in plan"}
                return

            plan.update_version()
            logger.debug(f"Updated step {step_id} in plan {plan_uuid}")

        elif operation == PlanOperation.REMOVE_STEP.value:
            if not step_id:
                yield {"error": "step_id is required for remove_step operation"}
                return

            # Find and remove the step
            original_length = len(plan.steps)
            plan.steps = [step for step in plan.steps if step.id != step_id]

            if len(plan.steps) == original_length:
                yield {"error": f"Step {step_id} not found in plan"}
                return

            # Reorder remaining steps
            for i, step in enumerate(plan.steps):
                step.order = i

            plan.update_version()
            logger.debug(f"Removed step {step_id} from plan {plan_uuid}")

        elif operation == PlanOperation.COMPLETE_STEP.value:
            if not step_id:
                yield {"error": "step_id is required for complete_step operation"}
                return

            # Find and mark step as completed
            step_found = False
            for step in plan.steps:
                if step.id == step_id:
                    step.status = StepStatus.COMPLETED
                    step.updated_at = datetime.now()
                    step_found = True
                    break

            if not step_found:
                yield {"error": f"Step {step_id} not found in plan"}
                return

            plan.update_version()
            logger.debug(f"Completed step {step_id} in plan {plan_uuid}")

        else:
            yield {"error": f"Unknown operation: {operation}"}
            return

        # Return updated plan information
        updated_plan_data = {
            "plan_uuid": plan.uuid,
            "version": plan.version,
            "steps": [
                {
                    "id": step.id,
                    "content": step.content,
                    "status": step.status,
                    "order": step.order,
                }
                for step in plan.steps
            ],
            "updated_at": plan.updated_at.isoformat(),
        }

        yield updated_plan_data

    except Exception as e:
        logger.error(f"Error updating plan {plan_uuid}: {e}")
        yield {"error": f"Failed to update plan: {str(e)}"}
