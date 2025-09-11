"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
This enables the creation of living, dynamic plans that can evolve during conversations.
"""

import json
import uuid
from datetime import datetime
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool
from framework.models.agent_models import Plan, PlanStep, PlanUpdate
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Import the plan store from planning tool (shared storage)
from .planning import _plan_store


@tool(
    agent="MainAgent",
    tags=["planning", "update"],
    group="Plan Management",
    icon="pencil_square",
    description="Update an existing plan by adding, removing, or modifying steps"
)
async def update_plan(
    plan_uuid: str,
    operation: str,
    step_id: Optional[str] = None,
    step_content: Optional[str] = None,
    new_order: Optional[List[str]] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """
    Update an existing plan with various operations.

    Args:
        plan_uuid: The UUID of the plan to update
        operation: The type of update operation:
            - "add_step": Add a new step
            - "update_step": Modify an existing step
            - "remove_step": Delete a step
            - "complete_step": Mark a step as completed
            - "reorder_steps": Change step order
        step_id: ID of the step to operate on (required for most operations)
        step_content: New content for the step (for add/update operations)
        new_order: List of step IDs in new order (for reorder operations)

    Returns:
        Updated plan information
    """

    try:
        # Validate plan exists
        if plan_uuid not in _plan_store:
            yield {"error": f"Plan with UUID {plan_uuid} not found"}
            return

        plan = _plan_store[plan_uuid]

        # Create PlanUpdate object for validation
        update = PlanUpdate(
            plan_uuid=plan_uuid,
            operation=operation,
            step_id=step_id,
            step_data={"content": step_content} if step_content else None,
            new_order=new_order
        )

        # Perform the update operation
        if operation == "add_step":
            if not step_content:
                yield {"error": "step_content is required for add_step operation"}
                return

            # Generate new step ID
            new_step_id = f"step_{len(plan.steps) + 1}"
            new_step = PlanStep(
                id=new_step_id,
                content=step_content,
                order=len(plan.steps),
                created_at=datetime.now(),
                updated_at=datetime.now()
            )

            plan.steps.append(new_step)
            plan.updated_at = datetime.now()
            plan.version += 1

            logger.debug(f"Added step {new_step_id} to plan {plan_uuid}")

        elif operation == "update_step":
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

            plan.updated_at = datetime.now()
            plan.version += 1

            logger.debug(f"Updated step {step_id} in plan {plan_uuid}")

        elif operation == "remove_step":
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

            plan.updated_at = datetime.now()
            plan.version += 1

            logger.debug(f"Removed step {step_id} from plan {plan_uuid}")

        elif operation == "complete_step":
            if not step_id:
                yield {"error": "step_id is required for complete_step operation"}
                return

            # Find and mark step as completed
            step_found = False
            for step in plan.steps:
                if step.id == step_id:
                    step.status = "completed"
                    step.updated_at = datetime.now()
                    step_found = True
                    break

            if not step_found:
                yield {"error": f"Step {step_id} not found in plan"}
                return

            plan.updated_at = datetime.now()
            plan.version += 1

            logger.debug(f"Completed step {step_id} in plan {plan_uuid}")

        elif operation == "reorder_steps":
            if not new_order:
                yield {"error": "new_order is required for reorder_steps operation"}
                return

            # Validate that all step IDs exist
            existing_step_ids = {step.id for step in plan.steps}
            if set(new_order) != existing_step_ids:
                yield {"error": "new_order must contain all existing step IDs"}
                return

            # Reorder steps according to new_order
            step_map = {step.id: step for step in plan.steps}
            reordered_steps = []

            for i, step_id in enumerate(new_order):
                if step_id in step_map:
                    step = step_map[step_id]
                    step.order = i
                    step.updated_at = datetime.now()
                    reordered_steps.append(step)

            plan.steps = reordered_steps
            plan.updated_at = datetime.now()
            plan.version += 1

            logger.debug(f"Reordered steps in plan {plan_uuid}")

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
                    "order": step.order
                }
                for step in plan.steps
            ],
            "updated_at": plan.updated_at.isoformat(),
            "operation_completed": operation
        }

        yield updated_plan_data

    except Exception as e:
        logger.error(f"Error updating plan {plan_uuid}: {e}")
        yield {"error": f"Failed to update plan: {str(e)}"}
