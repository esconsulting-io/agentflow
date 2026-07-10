"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
Accepts a batch of updates in a single call so the agent can (for example) mark one
step complete and the next step in-progress atomically.
"""

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from framework import tool
from framework.artifacts.progress import artifact_result_delta_payload
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import PlanOperation, StepStatus
from framework.services.artifact_service import ArtifactService
from tools.internal.plan_contract import (
    MAX_PLAN_STEP_CONTENT_CHARS,
    MAX_PLAN_STEP_ID_CHARS,
    PLAN_ARTIFACT_TYPE,
    PLAN_STEP_ID_PATTERN,
    is_plan_steps_payload,
    is_plan_version,
)

logger = get_logger()

MAX_PLAN_UUID_CHARS = 64
MAX_PLAN_UPDATES = 20
PLAN_UUID_PATTERN = r"^\S+$"

PlanUuid = Annotated[str, Field(min_length=1, max_length=MAX_PLAN_UUID_CHARS, pattern=PLAN_UUID_PATTERN)]


class StepUpdate(BaseModel):
    """A single step update operation within a batch."""

    model_config = ConfigDict(extra="forbid")

    operation: PlanOperation
    step_id: str | None = Field(default=None, max_length=MAX_PLAN_STEP_ID_CHARS, pattern=PLAN_STEP_ID_PATTERN)
    step_content: str | None = Field(default=None, max_length=MAX_PLAN_STEP_CONTENT_CHARS)
    new_index: int | None = Field(default=None)


PlanUpdates = Annotated[list[StepUpdate], Field(min_length=1, max_length=MAX_PLAN_UPDATES)]
_PLAN_UPDATES_ADAPTER = TypeAdapter(PlanUpdates)


def _validate_plan_uuid(plan_uuid: Any) -> str:
    if (
        not isinstance(plan_uuid, str)
        or not plan_uuid
        or len(plan_uuid) > MAX_PLAN_UUID_CHARS
        or any(char.isspace() for char in plan_uuid)
    ):
        raise ToolError(
            tool_name="update_plan",
            message=(
                "plan_uuid must be a non-empty ID without whitespace "
                f"and no longer than {MAX_PLAN_UUID_CHARS} characters"
            ),
        )
    return plan_uuid


def _validate_updates(raw_updates: Any) -> list[StepUpdate]:
    if not isinstance(raw_updates, list) or not raw_updates:
        raise ToolError(tool_name="update_plan", message="updates list must not be empty")
    if len(raw_updates) > MAX_PLAN_UPDATES:
        raise ToolError(tool_name="update_plan", message=f"updates cannot include more than {MAX_PLAN_UPDATES} items")
    try:
        return _PLAN_UPDATES_ADAPTER.validate_python(raw_updates)
    except ValidationError as exc:
        first_error = exc.errors()[0]["msg"] if exc.errors() else str(exc)
        raise ToolError(tool_name="update_plan", message=f"updates payload is invalid: {first_error}") from exc


def _find_step(steps: list[dict[str, Any]], sid: str) -> dict[str, Any]:
    target = next((step for step in steps if step["id"] == sid), None)
    if not target:
        raise ToolError(tool_name="update_plan", message=f"Step {sid} not found in plan")
    return target


def _step_content(update: StepUpdate, *, operation: PlanOperation) -> str:
    step_content = update.step_content
    if not isinstance(step_content, str) or not step_content.strip():
        raise ToolError(
            tool_name="update_plan",
            message=f"step_content is required for {operation.value} operation",
        )
    content = step_content.strip()
    if len(content) > MAX_PLAN_STEP_CONTENT_CHARS:
        raise ToolError(
            tool_name="update_plan",
            message=f"step_content cannot exceed {MAX_PLAN_STEP_CONTENT_CHARS} characters",
        )
    return content


def _apply_update(steps: list[dict[str, Any]], update: StepUpdate) -> list[dict[str, Any]]:
    """Apply a single update operation to the steps list. Returns the (possibly new) list.

    ``new_index`` (used by ``add_step`` and ``move_step``) is a 0-based target position
    within the steps list AFTER the moved/removed step has been taken out; it is clamped
    into ``[0, len(steps)]`` (out-of-range is saturated, not rejected).
    """
    op = update.operation
    step_id = update.step_id

    if update.new_index is not None and op not in (PlanOperation.ADD_STEP, PlanOperation.MOVE_STEP):
        raise ToolError(tool_name="update_plan", message=f"new_index is not valid for {op.value} operation")

    if op == PlanOperation.ADD_STEP:
        content = _step_content(update, operation=PlanOperation.ADD_STEP)
        max_id = max(
            (
                int(sid.split("_", 1)[1])
                for sid in (step.get("id", "") for step in steps)
                if isinstance(sid, str) and sid.startswith("step_") and sid.split("_", 1)[1].isdigit()
            ),
            default=0,
        )
        new_step = {
            "id": f"step_{max_id + 1}",
            "content": content,
            "status": StepStatus.PENDING.value,
            "order": len(steps),
        }
        if update.new_index is None:
            steps.append(new_step)
        else:
            steps.insert(max(0, min(update.new_index, len(steps))), new_step)
            for idx, step in enumerate(steps):
                step["order"] = idx

    elif op == PlanOperation.UPDATE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for update_step operation")
        _find_step(steps, step_id)["content"] = _step_content(update, operation=PlanOperation.UPDATE_STEP)

    elif op == PlanOperation.REMOVE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for remove_step operation")
        original_len = len(steps)
        steps = [step for step in steps if step["id"] != step_id]
        if len(steps) == original_len:
            raise ToolError(tool_name="update_plan", message=f"Step {step_id} not found in plan")
        for idx, step in enumerate(steps):
            step["order"] = idx

    elif op == PlanOperation.MOVE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for move_step operation")
        if update.new_index is None:
            raise ToolError(tool_name="update_plan", message="new_index is required for move_step operation")
        moved_step = _find_step(steps, step_id)
        steps = [step for step in steps if step["id"] != step_id]
        steps.insert(max(0, min(update.new_index, len(steps))), moved_step)
        for idx, step in enumerate(steps):
            step["order"] = idx

    elif op == PlanOperation.START_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for start_step operation")
        _find_step(steps, step_id)["status"] = StepStatus.IN_PROGRESS.value

    elif op == PlanOperation.COMPLETE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for complete_step operation")
        _find_step(steps, step_id)["status"] = StepStatus.COMPLETED.value

    else:
        raise ToolError(tool_name="update_plan", message=f"Unknown operation: {op}")

    return steps


@tool(
    agent=["MainAgent", "SlackAgent"],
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
    plan_uuid: PlanUuid,
    updates: PlanUpdates,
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
            - operation: "add_step", "update_step", "remove_step", "move_step",
              "start_step", or "complete_step"
            - step_id: Target step ID in `step_n` format (required for all except add_step)
            - step_content: New step text (required for add_step and update_step)
            - new_index: 0-based target position (only for add_step and move_step). For
              add_step it inserts at that position; omit to append. For move_step it is
              required and places the step at that index in the list AFTER removal.
              Out-of-range values clamp to the ends; step ids and statuses are preserved.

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

        # Append a new step, or insert one at the front
        update_plan(
            "0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5",
            updates=[
                {"operation": "add_step", "step_content": "Verify data quality"},
                {"operation": "add_step", "step_content": "Confirm access", "new_index": 0},
            ],
        )

        # Move an existing step to the second position (preserves its id and status)
        update_plan(
            "0f9ec8d1-cc4f-4f1b-8f67-8473f06f22b5",
            updates=[{"operation": "move_step", "step_id": "step_4", "new_index": 1}],
        )
    """

    plan_uuid = _validate_plan_uuid(plan_uuid)
    validated_updates = _validate_updates(updates)

    conversation_id = kwargs.get("conversation_id")
    if not conversation_id:
        raise ToolError(tool_name="update_plan", message="update_plan requires conversation_id")

    message_id = kwargs.get("message_id")
    if not message_id:
        raise ToolError(tool_name="update_plan", message="update_plan requires message_id")

    # ``get_artifacts_by_conversation`` returns artifacts ordered by
    # ``(created_at, id)`` ascending, so the last match for a ``plan_uuid`` is the
    # newest instance. Select it deterministically rather than the first/oldest.
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    plan_artifact = next(
        (
            artifact
            for artifact in reversed(artifacts)
            if artifact.artifact_type == PLAN_ARTIFACT_TYPE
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

    artifact_id = plan_artifact.id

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

        if not isinstance(plan_artifact.content, dict):
            raise ToolError(
                tool_name="update_plan",
                message=f"Plan artifact {artifact_id} has invalid content payload",
            )
        content = plan_artifact.content
        version = content.get("version")
        if not is_plan_version(version):
            raise ToolError(
                tool_name="update_plan",
                message=f"Plan artifact {artifact_id} has invalid version payload",
            )
        steps = content.get("steps", [])
        if not is_plan_steps_payload(steps):
            raise ToolError(
                tool_name="update_plan",
                message=f"Plan artifact {artifact_id} has invalid steps payload",
            )

        next_steps = [dict(step) for step in steps]

        for update in validated_updates:
            next_steps = _apply_update(next_steps, update)

        next_version = version + 1
        updated_content = {
            **content,
            "plan_uuid": plan_uuid,
            "version": next_version,
            "steps": next_steps,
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

    if live_payload := artifact_result_delta_payload(
        artifact=updated_artifact,
        artifact_id=artifact_id,
        artifact_type=PLAN_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        content=updated_content,
    ):
        yield live_payload

    yield {
        "artifact_id": artifact_id,
        "artifact_type": PLAN_ARTIFACT_TYPE,
        "plan_uuid": plan_uuid,
        "version": next_version,
        "steps": next_steps,
    }
