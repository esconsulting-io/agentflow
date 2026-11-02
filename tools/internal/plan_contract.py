"""Shared contract for ``draft_plan`` tool artifacts."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError, field_validator, model_validator

from framework.models.agent_models import StepStatus

PLAN_ARTIFACT_TYPE = "draft_plan"
# The two tools that write plan state. The turn loop watches for these when
# deciding whether a plan has gone stale (non-plan tool work without a status
# update). Kept here so the writers and the staleness watcher share one list.
PLAN_TOOL_NAMES = frozenset({"planning", "update_plan"})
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


def is_plan_version(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= PLAN_VERSION


def is_plan_step_payload(step: Any, *, expected_order: int, seen_step_ids: set[str]) -> bool:
    try:
        parsed = DraftPlanStep.model_validate(step)
    except ValidationError:
        return False
    if parsed.id in seen_step_ids or parsed.order != expected_order:
        return False

    seen_step_ids.add(parsed.id)
    return True


def is_plan_steps_payload(steps: Any) -> bool:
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
