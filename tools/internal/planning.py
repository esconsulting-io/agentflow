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
from framework.tools.artifact_output import ARTIFACT_OUTPUT_KIND
from tools.internal.plan_contract import (
    MAX_PLAN_STEP_CONTENT_CHARS,
    MAX_PLAN_STEPS,
    MAX_PLAN_TITLE_CHARS,
    MIN_PLAN_STEPS,
    PLAN_ARTIFACT_TYPE,
    PLAN_VERSION,
    build_plan_content,
    build_plan_steps,
    is_plan_steps_payload,
)

logger = get_logger()

PlanTitle = Annotated[str, Field(min_length=1, max_length=MAX_PLAN_TITLE_CHARS)]
PlanStep = Annotated[str, Field(min_length=1, max_length=MAX_PLAN_STEP_CONTENT_CHARS)]
PlanSteps = Annotated[list[PlanStep], Field(min_length=MIN_PLAN_STEPS, max_length=MAX_PLAN_STEPS)]


def _plan_artifact_content(artifact: Any) -> dict[str, Any]:
    content = getattr(artifact, "content", None)
    return content if isinstance(content, dict) else {}


def _plan_artifact_state(artifact: Any) -> dict[str, Any]:
    state = getattr(artifact, "state", None)
    return state if isinstance(state, dict) else {}


def _plan_reference_steps(artifact: Any) -> list[dict[str, Any]]:
    steps = _plan_artifact_content(artifact).get("steps")
    if not isinstance(steps, list) or not steps:
        return []
    return steps if is_plan_steps_payload(steps) else []


def _is_reference_plan_artifact(artifact: Any) -> bool:
    if getattr(artifact, "artifact_type", None) != PLAN_ARTIFACT_TYPE:
        return False
    state = _plan_artifact_state(artifact)
    if state.get("stream_status") in {"error", "cancelled"}:
        return False
    return bool(_plan_reference_steps(artifact))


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
)
async def planning(
    title: PlanTitle,
    steps: PlanSteps,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[Any, None]:
    """
    Generate a structured, user-visible plan for a task that requires multiple steps.

    You author the plan directly: pass a short title and the ordered step bodies. The
    plan persists as a living artifact the user sees in the sidebar and that you advance
    with `update_plan` (which keys on the `artifact_id` returned here).

    Args:
        title: Short label for the plan — a task name, not a sentence. Good:
            "Onboard ACME to health scores". Bad: a paragraph restating the request.
        steps: Ordered list of short, actionable step descriptions in execution order
            (e.g. "Pull ACME's ARR and renewal date", "Compute the health score"). Each
            becomes a `step_N` step so `update_plan` can target it. Use 3-10 steps for a
            typical task.

    Returns:
        An ArtifactOutput with the plan handle, version, title, and steps.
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

    if live_payload := artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact.id,
        artifact_type=PLAN_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        content=content,
        presentation_kind=ARTIFACT_OUTPUT_KIND,
    ):
        yield live_payload

    logger.debug(f"Created plan artifact {artifact.id} with {len(step_bodies)} steps")

    yield {
        "kind": ARTIFACT_OUTPUT_KIND,
        "artifact_id": artifact.id,
        "artifact_type": PLAN_ARTIFACT_TYPE,
        "version": PLAN_VERSION,
        "title": title,
        "steps": content["steps"],
    }
