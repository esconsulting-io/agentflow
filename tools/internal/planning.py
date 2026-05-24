"""
Planning capability tool for agents.

Uses @tool decorator and shared LLM service for clean, consistent execution.
"""

from collections.abc import AsyncGenerator
from typing import Annotated, Any
import uuid

from pydantic import Field

from config.settings import DEFAULT_PLANNING_LLM_CONFIG, MAIN_AGENT_NAME
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.litellm_service import LiteLLMService
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.prompts.templates import PLANNING_PROMPT
from framework.prompts.utils import format_conversation_history
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.utils.serialization import safe_json_loads

logger = get_logger()

_PLAN_ARTIFACT_TYPE = "draft_plan"
MAX_PLANNING_QUERY_CHARS = 8000
PlanningQuery = Annotated[str, Field(min_length=1, max_length=MAX_PLANNING_QUERY_CHARS)]


@tool(
    agent=MAIN_AGENT_NAME,
    label="Create Plan",
    tags=["planning", "capability"],
    group="Agent Capabilities",
    icon="queue_list",
)
async def planning(
    query: PlanningQuery,
    conversation_history: list[dict] | None = None,
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """
    Generate a structured plan for complex queries with detailed progress tracking.

    Creates living plans with unique UUIDs that can be modified using the update_plan tool.
    Plans persist across conversation turns and can evolve as requirements change.

    Returns plan with UUID for future reference and updates.

    Args:
        query: The user request to plan. The generated plan returns deterministic
            step IDs in `step_n` format (e.g. `step_1`, `step_2`) so `update_plan`
            can target steps deterministically.
        conversation_history: Optional recent conversation history for context.
    """
    if not isinstance(query, str) or not query.strip() or len(query.strip()) > MAX_PLANNING_QUERY_CHARS:
        raise ToolError(
            f"query must be a non-empty string no longer than {MAX_PLANNING_QUERY_CHARS} characters.",
            tool_name="planning",
        )
    query = query.strip()

    # Get shared LLM service
    llm_service = ServiceRegistry.get("llm_service", LiteLLMService)

    # Use default planning LLM config
    llm_config = DEFAULT_PLANNING_LLM_CONFIG.copy()

    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        conversation_text = format_conversation_history(conversation_history[-5:])  # Last 5 messages

    # Prepare plan context for LLM (hidden from user but visible to LLM)
    plan_context = ""
    conversation_id = kwargs.get("conversation_id")
    if conversation_id:
        artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
        existing_plans = [a for a in artifacts if a.artifact_type == _PLAN_ARTIFACT_TYPE]
        if existing_plans:
            plan_context = "\n\nEXISTING ACTIVE PLANS (for reference only - do not display to user):\n"
            for artifact in existing_plans[-3:]:
                content = artifact.content if isinstance(artifact.content, dict) else {}
                plan_uuid = content.get("plan_uuid", artifact.id)
                original_query = content.get("original_query", "")
                steps = content.get("steps", [])
                completed_steps = sum(
                    1 for step in steps if isinstance(step, dict) and step.get("status") == "completed"
                )
                progress = (completed_steps / len(steps)) * 100.0 if steps else 0.0

                plan_context += f"Plan UUID: {plan_uuid}\n"
                plan_context += f"Original Query: {original_query}\n"
                plan_context += f"Progress: {progress:.1f}% complete\n"
                plan_context += "Current Steps:\n"
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    status = step.get("status")
                    status_icon = "✅" if status == "completed" else "⏳" if status == "in_progress" else "⬜"
                    plan_context += f"  {status_icon} {step.get('content', '')}\n"
                plan_context += "\n"

    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get("_context", {}).get("llm_config_override")
    if llm_config_override:
        logger.debug(f"Applying LLM config override to planning: {llm_config_override}")
        llm_config.update(llm_config_override)

    llm_config["response_format"] = strict_json_schema(
        "planning_result",
        {"plan_steps": {"type": "array", "items": {"type": "string"}}},
        ["plan_steps"],
    )

    # Prepare LLM messages
    planning_task_description = (
        f"User Query to plan for:\n{query}\n\nConversation History:\n{conversation_text}{plan_context}"
    )
    user_content = planning_task_description + "\n\n" + PLANNING_PROMPT

    messages = [
        {"role": "user", "content": user_content},
    ]

    # Create LLM call params (no streaming — we need the full response before processing)
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=False)

    completion = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=False,
        reasoning_effort=kwargs.get("reasoning_effort"),
        tenant_id=get_tenant_id(),
        model_use_case="planning",
    )

    response_content = ""
    if completion and completion.choices:
        response_content = completion.choices[0].message.content or ""

    # Process the complete response and yield the final result with UUID
    if not response_content:
        raise ToolError("planning produced empty response content", tool_name="planning")

    # Parse the final JSON response
    result_data = safe_json_loads(response_content)
    if not result_data or not isinstance(result_data, dict):
        raise ToolError("planning response was not a valid JSON object", tool_name="planning")

    plan_uuid = str(uuid.uuid4())
    raw_steps = result_data.get("plan_steps", [])
    if (
        not isinstance(raw_steps, list)
        or not raw_steps
        or not all(isinstance(step, str) and step.strip() for step in raw_steps)
    ):
        raise ToolError(
            "planning response must contain a non-empty string array in plan_steps",
            tool_name="planning",
        )

    if not conversation_id:
        raise ToolError("planning requires conversation_id to persist plan artifacts", tool_name="planning")
    message_id = kwargs.get("message_id")
    if not message_id:
        raise ToolError("planning requires message_id to persist plan artifacts", tool_name="planning")

    plan_steps: list[dict[str, Any]] = []
    for i, content in enumerate(raw_steps):
        step_content = content.strip()
        plan_steps.append(
            {
                "id": f"step_{i + 1}",
                "content": step_content,
                "status": "pending",
                "order": len(plan_steps),
            }
        )

    artifact_content = {
        "plan_uuid": plan_uuid,
        "version": 1,
        "original_query": query,
        "steps": plan_steps,
    }

    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_PLAN_ARTIFACT_TYPE,
        content=artifact_content,
        created_by_part_id=message_id,
    )

    tool_result = {
        "artifact_id": artifact.id,
        "plan_uuid": plan_uuid,
        "version": 1,
        "plan_steps": plan_steps,
    }

    logger.debug(f"Created plan artifact {artifact.id} for plan_uuid {plan_uuid}")
    yield tool_result
