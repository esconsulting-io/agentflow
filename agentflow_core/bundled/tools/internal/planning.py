"""
Planning capability tool for agents.

The calling agent authors the plan directly: it passes the title and the ordered
step bodies as tool arguments, and this tool persists them as a ``draft_plan``
artifact. There is no second LLM call — the plan IS the agent's arguments (as in
the Claude Code / Codex plan tools).
"""

from collections.abc import AsyncGenerator
from typing import Annotated, Any

from pydantic import Field, StringConstraints

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.artifacts.plans import (
    MAX_PLAN_STEP_CONTENT_CHARS,
    MAX_PLAN_STEPS,
    MAX_PLAN_TITLE_CHARS,
    MIN_PLAN_STEPS,
    PLAN_ARTIFACT_TYPE,
    PLAN_VERSION,
    build_plan_content,
    build_plan_steps,
)
from agentflow_core.artifacts.progress import artifact_result_delta_payload
from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

PlanTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_PLAN_TITLE_CHARS)]
PlanStep = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_PLAN_STEP_CONTENT_CHARS)
]
PlanSteps = Annotated[list[PlanStep], Field(min_length=MIN_PLAN_STEPS, max_length=MAX_PLAN_STEPS)]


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
    Create a visible plan when requested or useful for tracking dependencies, decisions or blockers.

    You author the plan directly: pass a short title and the ordered step bodies. The
    plan persists as a living artifact that you present and advance with `update_artifact`
    (which keys on the sole ID returned in `artifact_ids`). Returns {artifact_ids, version,
    title, steps}; steps get ids step_1, step_2, ... in order. Update it at meaningful milestones.
    For planning-only requests, leave execution pending and stop after presenting the plan.
    To change an existing plan use `update_artifact`; do not create a second plan. Inside goal
    work, use the goal journal and criteria instead of a plan.

    Args:
        title: Short label for the plan — a task name, not a sentence. Good:
            "Onboard ACME to health scores". Bad: a paragraph restating the request.
        steps: Ordered list of short, actionable step descriptions in execution order
            (e.g. "Pull ACME's ARR and renewal date", "Compute the health score"). Each
            becomes a `step_N` step so `update_artifact` can target it. 1-20 steps; 3-10 for a
            typical task.

    Returns:
        The plan summary plus ``artifact_ids`` containing the plan reference.
    """
    conversation_id = runtime.conversation.conversation_id
    if not isinstance(conversation_id, str) or not conversation_id:
        raise ToolError("planning requires conversation_id to persist plan artifacts", tool_name="planning")
    message_id = runtime.conversation.message_id
    if not isinstance(message_id, str) or not message_id:
        raise ToolError("planning requires message_id to persist plan artifacts", tool_name="planning")

    content = build_plan_content(title, build_plan_steps(steps))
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

    logger.debug(f"Created plan artifact {artifact.id} with {len(steps)} steps")

    yield {
        "artifact_ids": [artifact.id],
        "version": PLAN_VERSION,
        "content_hash": canonical_json_hash(artifact.content),
        "title": title,
        "steps": content["steps"],
    }
