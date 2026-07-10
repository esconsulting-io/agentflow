"""
Plan Update Tool

Allows the LLM to update existing plans by adding, removing, or modifying steps.
Accepts a batch of updates in a single call so the agent can (for example) mark one
step complete and the next step in-progress atomically.
"""

from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from framework import tool
from framework.artifacts.progress import artifact_result_delta_payload
from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError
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
_MAX_VERSION_RETRIES = 3

PlanUuid = Annotated[str, Field(min_length=1, max_length=MAX_PLAN_UUID_CHARS, pattern=PLAN_UUID_PATTERN)]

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


class PlanStepUpdateFields(BaseModel):
    """Fields shared by agent and user plan-step mutations."""

    model_config = ConfigDict(extra="forbid")

    step_id: str | None = Field(default=None, max_length=MAX_PLAN_STEP_ID_CHARS, pattern=PLAN_STEP_ID_PATTERN)
    step_content: str | None = Field(default=None, max_length=MAX_PLAN_STEP_CONTENT_CHARS)
    new_index: int | None = Field(default=None)


class StepUpdate(PlanStepUpdateFields):
    """An agent-facing plan update operation."""

    operation: Literal[
        PlanOperation.ADD_STEP,
        PlanOperation.UPDATE_STEP,
        PlanOperation.REMOVE_STEP,
        PlanOperation.MOVE_STEP,
        PlanOperation.START_STEP,
        PlanOperation.COMPLETE_STEP,
    ]


class UserStepUpdate(PlanStepUpdateFields):
    """A user-facing plan update operation."""

    operation: Literal[
        PlanOperation.ADD_STEP,
        PlanOperation.UPDATE_STEP,
        PlanOperation.REMOVE_STEP,
        PlanOperation.MOVE_STEP,
        PlanOperation.SET_STATUS,
    ]
    status: StepStatus | None = Field(default=None)


PlanUpdates = Annotated[list[StepUpdate], Field(min_length=1, max_length=MAX_PLAN_UPDATES)]
_PLAN_UPDATES_ADAPTER = TypeAdapter(PlanUpdates)

# (artifact_id, new content, expected version) -> stored artifact, or None if it vanished.
PersistPlanFn = Callable[[str, dict[str, Any], int], Awaitable[ArtifactData | None]]


@dataclass(frozen=True)
class PlanApplyResult:
    """Outcome of a persisted batch of plan step updates."""

    updated_artifact: ArtifactData
    updated_content: dict[str, Any]
    next_steps: list[dict[str, Any]]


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
        updates = _PLAN_UPDATES_ADAPTER.validate_python(raw_updates)
    except ValidationError as exc:
        first_error = exc.errors()[0]["msg"] if exc.errors() else str(exc)
        raise ToolError(tool_name="update_plan", message=f"updates payload is invalid: {first_error}") from exc
    return updates


def _find_step(steps: list[dict[str, Any]], sid: str) -> dict[str, Any]:
    target = next((step for step in steps if step["id"] == sid), None)
    if not target:
        raise PlanStepNotFoundError(sid)
    return target


def _set_step_status(steps: list[dict[str, Any]], step_id: str, status: str) -> None:
    _find_step(steps, step_id)["status"] = status


def _step_content(update: PlanStepUpdateFields, *, operation: PlanOperation) -> str:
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


def _apply_update(steps: list[dict[str, Any]], update: StepUpdate | UserStepUpdate) -> list[dict[str, Any]]:
    """Apply a single update operation to the steps list. Returns the (possibly new) list.

    ``new_index`` (used by ``add_step`` and ``move_step``) is a 0-based target position
    within the steps list AFTER the moved/removed step has been taken out; it is clamped
    into ``[0, len(steps)]`` (out-of-range is saturated, not rejected).
    """
    op = update.operation
    step_id = update.step_id
    step_status = update.status if isinstance(update, UserStepUpdate) else None

    if update.new_index is not None and op not in (PlanOperation.ADD_STEP, PlanOperation.MOVE_STEP):
        raise ToolError(tool_name="update_plan", message=f"new_index is not valid for {op.value} operation")

    if step_status is not None and op != PlanOperation.SET_STATUS:
        raise ToolError(tool_name="update_plan", message=f"status is not valid for {op.value} operation")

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
            insert_at = max(0, min(update.new_index, len(steps)))
            new_step["order"] = insert_at
            steps.insert(insert_at, new_step)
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
            raise PlanStepNotFoundError(step_id)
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
        _set_step_status(steps, step_id, StepStatus.IN_PROGRESS.value)

    elif op == PlanOperation.COMPLETE_STEP:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for complete_step operation")
        _set_step_status(steps, step_id, StepStatus.COMPLETED.value)

    elif op == PlanOperation.SET_STATUS:
        if not step_id:
            raise ToolError(tool_name="update_plan", message="step_id is required for set_status operation")
        if step_status is None:
            raise ToolError(tool_name="update_plan", message="status is required for set_status operation")
        _set_step_status(steps, step_id, step_status.value)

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

    async def _persist(target_id: str, updated_content: dict[str, Any], expected_version: int) -> ArtifactData | None:
        return await ArtifactService.update_artifact_content(
            artifact_id=target_id,
            content=updated_content,
            updated_by_part_id=message_id,
            expected_version=expected_version,
        )

    try:
        result = await apply_plan_step_updates(artifact=plan_artifact, updates=validated_updates, persist=_persist)
    except (PlanStepNotFoundError, PlanArtifactMissingError, OptimisticLockError) as e:
        raise ToolError(tool_name="update_plan", message=str(e)) from e

    if live_payload := artifact_result_delta_payload(
        artifact=result.updated_artifact,
        artifact_id=artifact_id,
        artifact_type=PLAN_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        content=result.updated_content,
    ):
        yield live_payload

    yield {
        "artifact_id": artifact_id,
        "artifact_type": PLAN_ARTIFACT_TYPE,
        "plan_uuid": plan_uuid,
        "version": result.updated_content["version"],
        "steps": result.next_steps,
    }
