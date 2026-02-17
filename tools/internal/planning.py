"""
Planning capability tool for agents.

Uses @tool decorator and shared LLM service for clean, consistent execution.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any

from config.settings import DEFAULT_PLANNING_LLM_CONFIG
from framework import tool
from framework.llm.llm_protocol import LLMService
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.prompts.templates import PLANNING_PROMPT
from framework.prompts.utils import format_conversation_history
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.utils.serialization import safe_json_loads

logger = get_logger()

_PLAN_ARTIFACT_TYPE = "draft_plan"


@tool(
    agent="MainAgent",
    label="Create Plan",
    tags=["planning", "capability"],
    group="Agent Capabilities",
    icon="queue_list",
)
async def planning(
    query: str,
    conversation_history: list[dict] | None = None,
    **kwargs,  # Framework-injected context
) -> AsyncGenerator[Any, None]:  # Keep Any since this streams strings and ends with PlanningResult
    """
    Generate a structured plan for complex queries with detailed progress tracking.

    Creates living plans with unique UUIDs that can be modified using the update_plan tool.
    Plans persist across conversation turns and can evolve as requirements change.

    Returns plan with UUID for future reference and updates.

    Args:
        query: The user request to plan. The generated plan returns normalized
            step IDs in `step_n` format (e.g. `step_1`, `step_2`) so `update_plan`
            can target steps deterministically.
        conversation_history: Optional recent conversation history for context.
    """
    # Get shared LLM service
    llm_service = ServiceRegistry.get("llm_service", LLMService)
    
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
                plan_uuid = content.get("plan_uuid", artifact.artifact_id)
                original_query = content.get("original_query", "")
                steps = content.get("steps", [])
                completed_steps = sum(1 for step in steps if isinstance(step, dict) and step.get("status") == "completed")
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

    # Add response format for standard JSON parsing (not schema)
    llm_config["response_format"] = {"type": "json_object"}

    # Prepare LLM messages
    planning_task_description = (
        f"User Query to plan for:\n{query}\n\nConversation History:\n{conversation_text}{plan_context}"
    )
    user_content = planning_task_description + "\n\n" + PLANNING_PROMPT

    messages = [
        {"role": "user", "content": user_content},
    ]

    # Create LLM call params for streaming
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=True)

    # Call LLM service with streaming enabled
    completion_stream = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=True,
        reasoning_effort=kwargs.get("reasoning_effort"),
    )

    # ---------------------------------------------------------------------
    # Collect LLM response completely, then process and yield once
    # ---------------------------------------------------------------------
    response_content: str = ""

    try:
        if completion_stream is not None:
            async for chunk in completion_stream:  # type: ignore
                if chunk.choices and chunk.choices[0].delta.content:
                    chunk_content = chunk.choices[0].delta.content
                    response_content += chunk_content
                    # Don't yield individual chunks - we'll process and yield the complete result

    except Exception as e:
        logger.error(f"Error collecting planning response: {e}")
        response_content = ""

    # Process the complete response and yield the final result with UUID
    if not response_content:
        raise ValueError("planning produced empty response content")

    # Parse the final JSON response
    result_data = safe_json_loads(response_content)
    if not result_data or not isinstance(result_data, dict):
        raise ValueError("planning response was not valid JSON object")

    plan_uuid = str(uuid.uuid4())
    raw_steps = result_data.get("plan_steps", [])
    if not isinstance(raw_steps, list):
        raise ValueError("planning response must contain plan_steps array")

    if not conversation_id:
        raise ValueError("planning requires conversation_id to persist plan artifacts")
    message_id = kwargs.get("message_id")
    if not message_id:
        raise ValueError("planning requires message_id to persist plan artifacts")

    normalized_steps: list[dict[str, Any]] = []
    for i, step_data in enumerate(raw_steps):
        if isinstance(step_data, str):
            content = step_data.strip()
        elif isinstance(step_data, dict):
            content = str(step_data.get("content", "")).strip()
        else:
            content = str(step_data).strip()

        if not content:
            continue

        normalized_steps.append(
            {
                "id": f"step_{i + 1}",
                "content": content,
                "status": "pending",
                "order": len(normalized_steps),
            }
        )

    if len(normalized_steps) == 0:
        raise ValueError("planning produced no actionable plan steps after normalization")

    artifact_content = {
        "plan_uuid": plan_uuid,
        "version": 1,
        "original_query": query,
        "steps": normalized_steps,
    }

    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_PLAN_ARTIFACT_TYPE,
        content=artifact_content,
        created_by_part_id=message_id,
    )

    tool_result = {
        "artifact_id": artifact.artifact_id,
        "plan_uuid": plan_uuid,
        "version": 1,
        "plan_steps": normalized_steps,
    }

    logger.debug(f"Created plan artifact {artifact.artifact_id} for plan_uuid {plan_uuid}")
    yield tool_result
