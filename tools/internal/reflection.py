"""
Reflection capability tool for agents.

Uses @tool decorator and shared LLM service for clean, consistent execution.
Performs single LLM call to assess adequacy and provide critique if needed.
"""

from collections.abc import AsyncGenerator

from config.settings import DEFAULT_REFLECTION_LLM_CONFIG
from framework import tool
from framework.llm.llm_protocol import LLMService
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import ReflectionResult
from framework.models.core_models import LLMParams
from framework.prompts.templates import REFLECTION_PROMPT
from framework.prompts.utils import format_conversation_history
from framework.services.service_registry import ServiceRegistry
from framework.utils.serialization import safe_json_loads

logger = get_logger()


@tool(
    agent="MainAgent",
    label="Evaluate Response",
    tags=["reflection", "evaluation"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    description=(
        "Evaluate whether a draft response is adequate for the user query and "
        "return critique when revision is needed."
    ),
)
async def reflection(
    response: str,
    original_query: str,
    conversation_history: list[dict] | None = None,
    **kwargs,
) -> AsyncGenerator[ReflectionResult, None]:
    """
    Evaluate response quality for the current turn.

    Use this after drafting an answer to decide whether the response is ready
    to return or should be revised. The tool returns a structured
    `ReflectionResult` payload.

    Returns:
        - adequate: whether the response is acceptable as-is
        - critique: concise feedback for revision (empty when adequate)
    """
    # Get shared LLM service
    llm_service = ServiceRegistry.get("llm_service", LLMService)
    
    # Use default reflection LLM config
    llm_config = DEFAULT_REFLECTION_LLM_CONFIG.copy()

    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        conversation_text = format_conversation_history(conversation_history[-5:])

    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get("_context", {}).get("llm_config_override")
    if llm_config_override:
        logger.debug(f"Applying LLM config override to reflection: {llm_config_override}")
        llm_config.update(llm_config_override)

    # Add response format for JSON parsing
    llm_config["response_format"] = {"type": "json_object"}

    # Format the reflection prompt with actual content
    reflection_prompt = REFLECTION_PROMPT.format(
        original_user_query=original_query,
        conversation_history_text=conversation_text,
        agent_answer=response,
    )

    # Prepare LLM messages
    messages = [
        {"role": "user", "content": reflection_prompt},
    ]

    # Create LLM call params for streaming
    params = LLMParams.from_config(config=llm_config, messages=messages, stream=True)

    # Single LLM call for assessment and critique with streaming enabled
    completion_stream = await llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=True,
        reasoning_effort=kwargs.get("reasoning_effort"),
    )

    # Stream and collect response
    reflection_content = ""
    try:
        if completion_stream:
            async for chunk in completion_stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    reflection_content += chunk.choices[0].delta.content
    except Exception as e:
        logger.error(f"Error streaming reflection response: {e}")
        reflection_content = ""

    # Parse reflection result
    fallback_result = {
        "adequate": True,  # Default to adequate if parsing fails
        "critique": "",
    }

    reflection_data = safe_json_loads(reflection_content, fallback=fallback_result, context="reflection_response")

    is_adequate = reflection_data.get("adequate", True)
    critique = reflection_data.get("critique", "")

    logger.info(
        f"Reflection assessment: adequate={is_adequate}, critique='{critique[:100] if critique else 'None'}...'"
    )

    # Create standardized result using Pydantic model
    result = ReflectionResult(adequate=is_adequate, critique=critique)

    yield result
