"""
Planning capability tool for agents.

The calling agent authors the plan directly: it passes the title and the ordered
step bodies as tool arguments, and this tool persists them as a ``draft_plan``
artifact. There is no second LLM call — the plan IS the agent's arguments (as in
the Claude Code / Codex plan tools).
"""

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import Field

from framework import ToolRuntimeContext, tool
from framework.artifacts.progress import artifact_result_delta_payload
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ArtifactService
from tools.internal.plan_contract import (
    MAX_PLAN_STEP_CONTENT_CHARS,
    MAX_PLAN_STEPS,
    MAX_PLAN_TITLE_CHARS,
    MIN_PLAN_STEPS,
    PLAN_ARTIFACT_TYPE,
    PLAN_VERSION,
    DraftPlanContent,
    DraftPlanStep,
    build_plan_content,
    build_plan_steps,
)

logger = get_logger()

PlanTitle = Annotated[str, Field(min_length=1, max_length=MAX_PLAN_TITLE_CHARS)]
PlanStep = Annotated[str, Field(min_length=1, max_length=MAX_PLAN_STEP_CONTENT_CHARS)]
PlanSteps = Annotated[list[PlanStep], Field(min_length=MIN_PLAN_STEPS, max_length=MAX_PLAN_STEPS)]


async def latest_plan_steps(conversation_id: str) -> list[DraftPlanStep] | None:
    """Steps of the conversation's most recently updated active plan, or ``None`` when it has none.

    Reads the persisted ``draft_plan`` artifacts (not the model-visible tool results), so user edits made from the
    sidebar count. A plan whose stream ended in ``error`` or ``cancelled`` is not active.
    """
    plans = [
        artifact
        for artifact in await ArtifactService.get_artifacts_by_conversation(conversation_id)
        if artifact.artifact_type == PLAN_ARTIFACT_TYPE
        and artifact.state.get("stream_status") not in {"error", "cancelled"}
    ]
    if not plans:
        return None
    freshest = max(plans, key=lambda artifact: (artifact.updated_at, artifact.id))
    return DraftPlanContent.model_validate(freshest.content).steps


def _validate_title(title: Any) -> str:
    if not isinstance(title, str) or not title.strip():
        raise ToolError("title is required and must be a non-empty string", tool_name="planning")
    cleaned = title.strip()
    if len(cleaned) > MAX_PLAN_TITLE_CHARS:
        raise ToolError(f"title cannot exceed {MAX_PLAN_TITLE_CHARS} characters", tool_name="planning")
    return cleaned


def _validate_steps(steps: Any) -> list[str]:
    if not isinstance(steps, list) or not steps:
        raise ToolError("steps must be a non-empty list of step descriptions", tool_name="planning")
    if len(steps) > MAX_PLAN_STEPS:
        raise ToolError(f"steps cannot include more than {MAX_PLAN_STEPS} items", tool_name="planning")
    cleaned: list[str] = []
    for index, step in enumerate(steps):
        if not isinstance(step, str) or not step.strip():
            raise ToolError(f"step {index + 1} must be a non-empty string", tool_name="planning")
        body = step.strip()
        if len(body) > MAX_PLAN_STEP_CONTENT_CHARS:
            raise ToolError(
                f"step {index + 1} cannot exceed {MAX_PLAN_STEP_CONTENT_CHARS} characters",
                tool_name="planning",
            )
        cleaned.append(body)
    return cleaned


@tool(
    label="Create Plan",
    tags=["planning"],
    group="Plan Management",
    icon="queue_list",
    required_artifacts=(PLAN_ARTIFACT_TYPE,),
    required_skills=("planning",),
)
async def planning(
    title: PlanTitle,
    steps: PlanSteps,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """
    Create a user-visible plan for a task with several distinct steps that you will carry out.

    You author the plan directly: pass a short title and the ordered step bodies. The
    plan persists as a living artifact that you present and advance with `update_plan`
    (which keys on the sole ID returned in `artifact_ids`). Returns {artifact_ids, version,
    title, steps}; steps get ids step_1, step_2, ... in order. Do not plan trivial or
    single-step work, plain questions, or a task you can finish in one or two tool calls.
    To change an existing plan use `update_plan`; do not create a second plan. Inside goal
    work, use the goal journal and criteria instead of a plan.

    Args:
        title: Short label for the plan — a task name, not a sentence. Good:
            "Onboard ACME to health scores". Bad: a paragraph restating the request.
        steps: Ordered list of short, actionable step descriptions in execution order
            (e.g. "Pull ACME's ARR and renewal date", "Compute the health score"). Each
            becomes a `step_N` step so `update_plan` can target it. 1-20 steps; 3-10 for a
            typical task.

    Returns:
        The plan summary plus ``artifact_ids`` containing the plan reference.
    """
    title = _validate_title(title)
    step_bodies = _validate_steps(steps)

    conversation_id = runtime.conversation.conversation_id
    if not isinstance(conversation_id, str) or not conversation_id:
        raise ToolError("planning requires conversation_id to persist plan artifacts", tool_name="planning")
    message_id = runtime.conversation.message_id
    if not isinstance(message_id, str) or not message_id:
        raise ToolError("planning requires message_id to persist plan artifacts", tool_name="planning")

    content = build_plan_content(title, build_plan_steps(step_bodies))
    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=PLAN_ARTIFACT_TYPE,
        content=content,
        created_by_part_id=message_id,
        validate_content=False,
    )

    yield artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact.id,
        artifact_type=PLAN_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        content=content,
    )

    logger.debug(f"Created plan artifact {artifact.id} with {len(step_bodies)} steps")

    yield {
        "artifact_ids": [artifact.id],
        "version": PLAN_VERSION,
        "title": title,
        "steps": content["steps"],
    }
