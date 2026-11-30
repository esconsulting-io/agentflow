"""Persisted plan content, user and agent edits, and optimistic retry semantics."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypeGuard

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator

from framework.database.base import ArtifactData
from framework.exceptions import OptimisticLockError, ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import PlanOperation, StepStatus
from framework.tools.clean_validation import AppliesWhen, ToolArgumentModel

logger = get_logger()

PLAN_ARTIFACT_TYPE = "draft_plan"
PLAN_VERSION = 1
MAX_PLAN_STEP_ID_CHARS = 64
MAX_PLAN_STEP_CONTENT_CHARS = 1000
MAX_PLAN_TITLE_CHARS = 80
MIN_PLAN_STEPS = 1
MAX_PLAN_STEPS = 20
PLAN_STEP_ID_PATTERN = r"^step_\d+$"
PLAN_STEP_KEYS = frozenset({"id", "content", "status", "order"})

# How much of a step's body to show in an edit-delta clause before eliding.
PLAN_DELTA_CONTENT_PREVIEW_CHARS = 60


class DraftPlanStep(BaseModel):
    """Strict persisted step contract for ``draft_plan`` artifacts."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=MAX_PLAN_STEP_ID_CHARS, pattern=PLAN_STEP_ID_PATTERN)
    content: str = Field(min_length=1, max_length=MAX_PLAN_STEP_CONTENT_CHARS)
    status: StepStatus
    order: StrictInt = Field(ge=0)

    @field_validator("content")
    @classmethod
    def _require_nonblank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("plan step content must not be blank")
        return value


class DraftPlanContent(BaseModel):
    """Strict persisted content contract for new and legacy ``draft_plan`` artifacts."""

    model_config = ConfigDict(extra="forbid")

    version: StrictInt = Field(ge=PLAN_VERSION)
    title: str | None = Field(default=None, min_length=1, max_length=MAX_PLAN_TITLE_CHARS)
    plan_uuid: str | None = Field(default=None, min_length=1)
    original_query: str | None = Field(default=None, min_length=1)
    steps: list[DraftPlanStep]

    @model_validator(mode="after")
    def _validate_step_identity_and_order(self) -> DraftPlanContent:
        if self.title is None and self.original_query is None:
            raise ValueError("draft plan requires title or original_query")
        step_ids = [step.id for step in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("plan step ids must be unique")
        if any(step.order != index for index, step in enumerate(self.steps)):
            raise ValueError("plan step order must match its array index")
        return self


def plan_step_id(index: int) -> str:
    return f"step_{index + 1}"


def build_plan_steps(contents: list[str]) -> list[dict[str, Any]]:
    """Build the ordered ``draft_plan`` step objects from a list of step bodies.

    Step ids are the deterministic ``step_N`` sequence (``update_plan`` targets them),
    every step starts ``pending``, and ``order`` equals the list index per the contract.
    """
    return [
        {"id": plan_step_id(index), "content": content, "status": StepStatus.PENDING.value, "order": index}
        for index, content in enumerate(contents)
    ]


def build_plan_content(title: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    """Assemble a fresh ``draft_plan`` content dict: version, title, and steps.

    The artifact row id is the plan's only identifier (``update_plan`` keys on it), so
    content carries no separate id. Legacy rows may also hold ``plan_uuid``/``original_query``;
    readers tolerate those extra keys, but new plans do not write them.
    """
    return {"version": PLAN_VERSION, "title": title, "steps": steps}


def is_plan_version(value: Any) -> TypeGuard[int]:
    return not isinstance(value, bool) and isinstance(value, int) and value >= PLAN_VERSION


def is_plan_step_payload(step: Any, *, expected_order: int, seen_step_ids: set[str]) -> bool:
    if not isinstance(step, dict):
        return False
    try:
        parsed = DraftPlanStep.model_validate(step)
    except ValidationError:
        return False
    if parsed.id in seen_step_ids or parsed.order != expected_order:
        return False

    seen_step_ids.add(parsed.id)
    return True


def is_plan_steps_payload(steps: Any) -> TypeGuard[list[dict[str, Any]]]:
    if not isinstance(steps, list):
        return False
    seen_step_ids: set[str] = set()
    return all(
        is_plan_step_payload(step, expected_order=index, seen_step_ids=seen_step_ids)
        for index, step in enumerate(steps)
    )


def _plan_step_preview(content: str) -> str:
    text = " ".join(content.split())
    if len(text) <= PLAN_DELTA_CONTENT_PREVIEW_CHARS:
        return text
    return text[: PLAN_DELTA_CONTENT_PREVIEW_CHARS - 1].rstrip() + "…"


def describe_user_plan_step_delta(old_steps: list[dict[str, Any]], new_steps: list[dict[str, Any]]) -> str | None:
    """Summarize a user's plan-step edits as attributed direction for the agent.

    Diffs two ``draft_plan`` step lists (each step ``{id, content, status, order}``,
    per the plan contract), matched by ``id``, and returns one concise sentence:

        The user made the following updates to the plan: removed step_3
        ("Propose three…"); added step_4 ("Compare…", pending); changed step_5
        status completed→in_progress. Follow the revised plan.

    Reports removed steps, added steps (id + content preview + status), reordered
    existing steps, content edits (old→new preview), and status changes.

    Both sides must satisfy the plan-steps contract (``id``/``content``/``status``
    /``order`` per step). A legacy row may predate the registered content schema,
    so a non-conforming payload yields ``None`` rather than unsafe field access.
    """
    if not is_plan_steps_payload(old_steps) or not is_plan_steps_payload(new_steps):
        return None

    old_by_id = {step["id"]: step for step in old_steps}
    new_by_id = {step["id"]: step for step in new_steps}

    clauses: list[str] = []

    for step in old_steps:
        if step["id"] not in new_by_id:
            clauses.append(f'removed {step["id"]} ("{_plan_step_preview(step["content"])}")')

    for step in new_steps:
        if step["id"] not in old_by_id:
            clauses.append(f'added {step["id"]} ("{_plan_step_preview(step["content"])}", {step["status"]})')

    old_common_ids = [step["id"] for step in old_steps if step["id"] in new_by_id]
    new_common_ids = [step["id"] for step in new_steps if step["id"] in old_by_id]
    if old_common_ids != new_common_ids:
        clauses.append(f"reordered existing steps to {', '.join(new_common_ids)}")

    for step in new_steps:
        old_step = old_by_id.get(step["id"])
        if old_step is None:
            continue
        if old_step["content"] != step["content"]:
            clauses.append(
                f'changed {step["id"]} text "{_plan_step_preview(old_step["content"])}"'
                f'→"{_plan_step_preview(step["content"])}"'
            )
        if old_step["status"] != step["status"]:
            clauses.append(f"changed {step['id']} status {old_step['status']}→{step['status']}")

    if not clauses:
        return None

    return f"The user made the following updates to the plan: {'; '.join(clauses)}. Follow the revised plan."


MAX_PLAN_UPDATES = 20
_MAX_VERSION_RETRIES = 3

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
    reload_artifact: Callable[[str], Awaitable[ArtifactData | None]],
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
            refreshed = await reload_artifact(artifact_id)
            if not refreshed:
                raise PlanArtifactMissingError(artifact_id)
            artifact = refreshed

        if not isinstance(artifact.content, dict):
            raise ToolError(tool_name="update_plan", message=f"Plan artifact {artifact_id} has invalid content payload")
        content = artifact.content
        version = content.get("version")
        if not is_plan_version(version):
            raise ToolError(tool_name="update_plan", message=f"Plan artifact {artifact_id} has invalid version payload")
        steps = content.get("steps")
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
