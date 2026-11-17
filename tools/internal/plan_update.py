"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
Accepts a batch of updates in a single call so the agent can (for example) mark one
step complete and the next step in-progress atomically.
"""

from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from framework import ToolRuntimeContext, tool
from framework.artifacts.progress import artifact_result_delta_payload
from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import PlanOperation, StepStatus
from framework.services.artifact_service import ArtifactService
from framework.tools.clean_validation import AppliesWhen, ToolArgumentModel
from tools.internal.cached_result import ARTIFACT_ID_PATTERN
from tools.internal.plan_contract import (
    MAX_PLAN_STEP_CONTENT_CHARS,
    MAX_PLAN_STEP_ID_CHARS,
    PLAN_ARTIFACT_TYPE,
    PLAN_STEP_ID_PATTERN,
    is_plan_steps_payload,
    is_plan_version,
)

logger = get_logger()

MAX_ARTIFACT_ID_CHARS = 132
MAX_PLAN_UPDATES = 20
_MAX_VERSION_RETRIES = 3

ArtifactId = Annotated[str, Field(min_length=1, max_length=MAX_ARTIFACT_ID_CHARS, pattern=ARTIFACT_ID_PATTERN)]
_ARTIFACT_ID_RE = re.compile(ARTIFACT_ID_PATTERN)

# Agents keep start_step/complete_step; user edits express every status through set_status.
USER_PLAN_OPERATIONS = frozenset(
    {
        PlanOperation.ADD_STEP,
        PlanOperation.UPDATE_STEP,
        PlanOperation.REMOVE_STEP,
        PlanOperation.MOVE_STEP,
        PlanOperation.SET_STATUS,
    }
)


class PlanStepNotFoundError(Exception):
    """A targeted step id is absent from the current plan (e.g. concurrently removed)."""

    def __init__(self, step_id: str) -> None:
        self.step_id = step_id
        super().__init__(f"Step {step_id} not found in plan")


class PlanArtifactMissingError(Exception):
    """The plan artifact could not be read while applying updates."""

    def __init__(self, artifact_id: str) -> None:
        self.artifact_id = artifact_id
        super().__init__(f"Plan artifact {artifact_id} not found")


class UserPlanOpError(Exception):
    """A user-submitted plan op is rejected: wrong artifact type, agent-only op, or malformed."""


PlanStepId = Annotated[str, Field(max_length=MAX_PLAN_STEP_ID_CHARS, pattern=PLAN_STEP_ID_PATTERN)]
PlanStepContent = Annotated[str, Field(max_length=MAX_PLAN_STEP_CONTENT_CHARS)]
_POSITIONAL_OPERATIONS = (PlanOperation.ADD_STEP.value, PlanOperation.MOVE_STEP.value)
_CONTENT_OPERATIONS = (PlanOperation.ADD_STEP.value, PlanOperation.UPDATE_STEP.value)


class StepUpdate(ToolArgumentModel):
    """An agent-facing plan update operation."""

    operation: Literal[
        PlanOperation.ADD_STEP,
        PlanOperation.UPDATE_STEP,
        PlanOperation.REMOVE_STEP,
        PlanOperation.MOVE_STEP,
        PlanOperation.START_STEP,
        PlanOperation.COMPLETE_STEP,
    ]
    step_id: Annotated[
        PlanStepId | None,
        AppliesWhen(
            "operation",
            ("update_step", "remove_step", "move_step", "start_step", "complete_step"),
            required=True,
        ),
    ] = None
    step_content: Annotated[PlanStepContent | None, AppliesWhen("operation", _CONTENT_OPERATIONS, required=True)] = None
    new_index: Annotated[int | None, AppliesWhen("operation", _POSITIONAL_OPERATIONS)] = None


class UserStepUpdate(ToolArgumentModel):
    """A user-facing plan update operation."""

    operation: Literal[
        PlanOperation.ADD_STEP,
        PlanOperation.UPDATE_STEP,
        PlanOperation.REMOVE_STEP,
        PlanOperation.MOVE_STEP,
        PlanOperation.SET_STATUS,
    ]
    step_id: Annotated[
        PlanStepId | None,
        AppliesWhen("operation", ("update_step", "remove_step", "move_step", "set_status"), required=True),
    ] = None
    step_content: Annotated[PlanStepContent | None, AppliesWhen("operation", _CONTENT_OPERATIONS, required=True)] = None
    new_index: Annotated[int | None, AppliesWhen("operation", _POSITIONAL_OPERATIONS)] = None
    status: Annotated[StepStatus | None, AppliesWhen("operation", ("set_status",), required=True)] = None


PlanUpdates = Annotated[list[StepUpdate], Field(min_length=1, max_length=MAX_PLAN_UPDATES)]

# (artifact_id, new content, expected version) -> stored artifact, or None if it vanished.
PersistPlanFn = Callable[[str, dict[str, Any], int], Awaitable[ArtifactData | None]]


@dataclass(frozen=True)
class PlanApplyResult:
    """Outcome of a persisted batch of plan step updates."""

    updated_artifact: ArtifactData
    updated_content: dict[str, Any]
    next_steps: list[dict[str, Any]]


def _validate_artifact_id(artifact_id: Any) -> str:
    if not isinstance(artifact_id, str) or _ARTIFACT_ID_RE.fullmatch(artifact_id) is None:
        raise ToolError(
            tool_name="update_plan",
            message="artifact_id must be the sole art_ ID in planning's artifact_ids result",
        )
    return artifact_id


def _find_step(steps: list[dict[str, Any]], sid: str) -> dict[str, Any]:
    target = next((step for step in steps if step["id"] == sid), None)
    if not target:
        raise PlanStepNotFoundError(sid)
    return target


def _set_step_status(steps: list[dict[str, Any]], step_id: str, status: str) -> None:
    _find_step(steps, step_id)["status"] = status


def _step_content(update: StepUpdate | UserStepUpdate) -> str:
    assert update.step_content is not None  # AppliesWhen requires step_content for add_step and update_step
    content = update.step_content.strip()
    if not content:
        raise ToolError(
            tool_name="update_plan", message=f"step_content is required for {update.operation.value} operation"
        )
    return content


def _step_id(update: StepUpdate | UserStepUpdate) -> str:
    assert update.step_id is not None  # AppliesWhen requires step_id for every operation except add_step
    return update.step_id


def _position(update: StepUpdate | UserStepUpdate, *, last: int) -> int:
    assert update.new_index is not None
    if not 0 <= update.new_index <= last:
        raise ToolError(
            tool_name="update_plan",
            message=(
                f"new_index {update.new_index} is out of range for {update.operation.value}: "
                f"use a position from 0 to {last}"
            ),
        )
    return update.new_index


def _apply_update(steps: list[dict[str, Any]], update: StepUpdate | UserStepUpdate) -> list[dict[str, Any]]:
    """Apply a single update operation to the steps list. Returns the (possibly new) list.

    ``new_index`` (used by ``add_step`` and ``move_step``) is a 0-based target position
    within the steps list AFTER the moved step has been taken out. A position outside
    ``[0, len(steps)]`` of that list is rejected.
    """
    op = update.operation

    if op == PlanOperation.ADD_STEP:
        content = _step_content(update)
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
            insert_at = _position(update, last=len(steps))
            new_step["order"] = insert_at
            steps.insert(insert_at, new_step)
            for idx, step in enumerate(steps):
                step["order"] = idx

    elif op == PlanOperation.UPDATE_STEP:
        _find_step(steps, _step_id(update))["content"] = _step_content(update)

    elif op == PlanOperation.REMOVE_STEP:
        step_id = _step_id(update)
        original_len = len(steps)
        steps = [step for step in steps if step["id"] != step_id]
        if len(steps) == original_len:
            raise PlanStepNotFoundError(step_id)
        for idx, step in enumerate(steps):
            step["order"] = idx

    elif op == PlanOperation.MOVE_STEP:
        step_id = _step_id(update)
        if update.new_index is None:
            raise ToolError(tool_name="update_plan", message="new_index is required for move_step operation")
        moved_step = _find_step(steps, step_id)
        steps = [step for step in steps if step["id"] != step_id]
        steps.insert(_position(update, last=len(steps)), moved_step)
        for idx, step in enumerate(steps):
            step["order"] = idx

    elif op == PlanOperation.START_STEP:
        _set_step_status(steps, _step_id(update), StepStatus.IN_PROGRESS.value)

    elif op == PlanOperation.COMPLETE_STEP:
        _set_step_status(steps, _step_id(update), StepStatus.COMPLETED.value)

    elif op == PlanOperation.SET_STATUS:
        assert isinstance(update, UserStepUpdate) and update.status is not None  # AppliesWhen requires status
        _set_step_status(steps, _step_id(update), update.status.value)

    else:
        raise ToolError(tool_name="update_plan", message=f"Unknown operation: {op}")

    return steps


async def apply_plan_step_updates(
    *,
    artifact: ArtifactData,
    updates: Sequence[StepUpdate | UserStepUpdate],
    persist: PersistPlanFn,
) -> PlanApplyResult:
    """Apply ``updates`` to a fresh copy of ``artifact``'s plan steps and persist under
    the content-``version`` optimistic lock, retrying against re-read state so
    non-overlapping writers merge instead of colliding. ``persist(artifact_id, content,
    expected_version)`` performs the version-checked write and returns the stored
    artifact (or None if it vanished). This is the single home for plan op application;
    the agent ``update_plan`` tool and the user-facing ops endpoint both drive it.

    Raises:
        PlanStepNotFoundError: a targeted step id is absent (e.g. concurrently removed).
        ToolError: an update is structurally invalid, or the stored plan is malformed.
        PlanArtifactMissingError: the artifact could not be re-read during a retry.
        OptimisticLockError: the optimistic lock could not be satisfied within the retry budget.
    """
    artifact_id = artifact.id
    updated_artifact: ArtifactData | None = None

    for attempt in range(_MAX_VERSION_RETRIES + 1):
        if attempt > 0:
            refreshed = await ArtifactService.get_artifact(artifact_id)
            if not refreshed:
                raise PlanArtifactMissingError(artifact_id)
            artifact = refreshed

        if not isinstance(artifact.content, dict):
            raise ToolError(tool_name="update_plan", message=f"Plan artifact {artifact_id} has invalid content payload")
        content = artifact.content
        version = content.get("version")
        if not is_plan_version(version):
            raise ToolError(tool_name="update_plan", message=f"Plan artifact {artifact_id} has invalid version payload")
        steps = content.get("steps", [])
        if not is_plan_steps_payload(steps):
            raise ToolError(tool_name="update_plan", message=f"Plan artifact {artifact_id} has invalid steps payload")

        next_steps = [dict(step) for step in steps]
        for update in updates:
            next_steps = _apply_update(next_steps, update)

        next_version = version + 1
        updated_content = {**content, "version": next_version, "steps": next_steps}

        try:
            updated_artifact = await persist(artifact_id, updated_content, version)
        except OptimisticLockError:
            if attempt == _MAX_VERSION_RETRIES:
                raise
            logger.warning(f"plan update optimistic lock conflict (attempt {attempt + 1}/{_MAX_VERSION_RETRIES})")
            continue

        if updated_artifact is None:
            raise PlanArtifactMissingError(artifact_id)
        return PlanApplyResult(
            updated_artifact=updated_artifact,
            updated_content=updated_content,
            next_steps=next_steps,
        )

    raise PlanArtifactMissingError(artifact_id)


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
        result = await apply_plan_step_updates(artifact=plan_artifact, updates=updates, persist=_persist)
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
