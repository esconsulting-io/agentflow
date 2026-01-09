"""
Planning capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
"""

import json
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime
from typing import Any

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.llm.openai_utils import convert_to_openai_messages
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import Plan, PlanStep, StepStatus
from framework.models.core_models import LLMParams
from framework.prompts.utils import format_conversation_history
from framework.utils.serialization import safe_json_loads

logger = get_logger()

# Simple in-memory plan store (will be replaced with proper persistence later)
_plan_store: dict[str, Plan] = {}


@tool(
    agent=MASTER_AGENT_NAME,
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
    """

    # -----------------------------------------------------------------------------
    # Resolve target agent
    # -----------------------------------------------------------------------------
    # Registry and settings import
    from config.settings import settings
    from app.endpoints.shared import get_agent_registry

    registry = get_agent_registry()

    # Extract agent name from framework context if available
    agent_name = kwargs.get("agent_name")
    agent = await registry.get_agent_by_name(agent_name) if agent_name else None

    # Fallback 1 → MASTER_AGENT_NAME from settings (allows env override)
    if not agent and settings and settings.MASTER_AGENT_NAME:
        agent = await registry.get_agent_by_name(settings.MASTER_AGENT_NAME)

    # Fallback 2 → If exactly one agent is registered, use that (helpful in unit tests or minimal setups)
    if not agent:
        agent_count = await registry.get_agent_count()
        if agent_count == 1:
            agent_configs = await registry.list_active_agents()
            if len(agent_configs) == 1:
                agent = await registry.get_agent_by_id(agent_configs[0].agent_id, use_cache=True)

    # Abort if we still don't have an agent reference
    # Note: Capability enable/disable settings only affect automatic execution in
    # base_agent.py. When tools are called directly (e.g. via API) they should
    # always be available, so surfacing a clear error here is important.
    if not agent:
        yield {"error": "No agent available for planning"}
        return

    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        normalized_history = convert_to_openai_messages(conversation_history)
        conversation_text = format_conversation_history(normalized_history[-5:])  # Last 5 messages

    # Prepare plan context for LLM (hidden from user but visible to LLM)
    plan_context = ""
    conversation_id = kwargs.get("conversation_id")
    if conversation_id:
        # Find plans associated with this conversation
        active_plans = [
            plan for plan in _plan_store.values() if plan.conversation_id == conversation_id and plan.status == "active"
        ]

        if active_plans:
            plan_context = "\n\nEXISTING ACTIVE PLANS (for reference only - do not display to user):\n"
            for plan in active_plans:
                plan_context += f"Plan UUID: {plan.uuid}\n"
                plan_context += f"Original Query: {plan.original_query}\n"
                completed_steps = sum(1 for step in plan.steps if step.status == StepStatus.COMPLETED)
                progress = (completed_steps / len(plan.steps)) * 100.0 if plan.steps else 0.0
                plan_context += f"Progress: {progress:.1f}% complete\n"
                plan_context += "Current Steps:\n"
                for step in plan.steps:
                    status_icon = (
                        "✅"
                        if step.status.value == "completed"
                        else "⏳" if step.status.value == "in_progress" else "⬜"
                    )
                    plan_context += f"  {status_icon} {step.content}\n"
                plan_context += "\n"

    # Get planning configuration
    planning_config = getattr(agent.config, "planning_config", None)
    llm_config = planning_config.llm_config.copy() if planning_config else agent.llm_config.copy()

    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get("_context", {}).get("llm_config_override")
    if llm_config_override:
        logger.debug(f"Applying LLM config override to planning: {llm_config_override}")
        llm_config.update(llm_config_override)

    # Add response format for standard JSON parsing (not schema)
    llm_config["response_format"] = {"type": "json_object"}

    # Get prompt template
    from framework.prompts.templates import PLANNING_PROMPT as DEFAULT_PLANNING_PROMPT

    prompt_template = (
        planning_config.prompt_template
        if planning_config and planning_config.prompt_template
        else DEFAULT_PLANNING_PROMPT
    )

    # Prepare LLM messages
    system_prompt = agent.system_prompt
    planning_task_description = (
        f"User Query to plan for:\n{query}\n\nConversation History:\n{conversation_text}{plan_context}"
    )
    user_content = planning_task_description + "\n\n" + prompt_template

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    # Ensure required keys exist by falling back to agent defaults when missing
    try:
        agent_llm_defaults = agent.config.llm_config or {}
    except Exception:
        agent_llm_defaults = {}
    if "model" not in llm_config and agent_llm_defaults.get("model"):
        llm_config["model"] = agent_llm_defaults["model"]
    if "temperature" not in llm_config and "temperature" in agent_llm_defaults:
        llm_config["temperature"] = agent_llm_defaults["temperature"]

    # Create LLM call params for streaming
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=True)

    # Call LLM service with streaming enabled
    completion_stream = await agent.llm_service.create_chat_completion(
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
    if response_content:
        try:
            # Parse the final JSON response
            result_data = safe_json_loads(response_content)
            if result_data and isinstance(result_data, dict):
                # Always generate UUID for plan tracking
                plan_uuid = str(uuid.uuid4())
                result_data["plan_uuid"] = plan_uuid

                # Create Plan object if there are plan steps
                if result_data.get("plan_steps") and len(result_data["plan_steps"]) > 0:
                    plan_steps = []
                    for i, step_data in enumerate(result_data["plan_steps"]):
                        # Create simple PlanStep from step data
                        if isinstance(step_data, str):
                            step = PlanStep(
                                id=str(i + 1),  # Simple numeric IDs: "1", "2", etc.
                                content=step_data,
                                order=i,
                                created_at=datetime.now(),
                                updated_at=datetime.now(),
                            )
                        else:
                            # Handle dict or other formats by extracting content
                            content = (
                                step_data.get("content", str(step_data))
                                if isinstance(step_data, dict)
                                else str(step_data)
                            )
                            step = PlanStep(
                                id=str(i + 1),  # Simple numeric IDs: "1", "2", etc.
                                content=content,
                                order=i,
                                created_at=datetime.now(),
                                updated_at=datetime.now(),
                            )
                        plan_steps.append(step)

                    plan = Plan(
                        uuid=plan_uuid,
                        steps=plan_steps,
                        conversation_id=kwargs.get("conversation_id"),
                        original_query=query,
                    )

                    # Store the plan
                    _plan_store[plan_uuid] = plan
                    logger.debug(f"Created and stored plan with UUID: {plan_uuid}")

                # Yield the complete final JSON once
                logger.debug(f"Yielding complete JSON with plan_uuid: {plan_uuid}")
                yield json.dumps(result_data, indent=2)

        except Exception as e:
            logger.error(f"Error post-processing planning response: {e}")
            # Fallback: yield the original response if processing fails
            if response_content:
                yield response_content
