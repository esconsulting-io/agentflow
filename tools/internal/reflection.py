"""
Reflection capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
Performs single LLM call to assess adequacy and provide critique if needed.
"""

import json
import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool
from config.settings import MASTER_AGENT_NAME
from framework.models.agent_models import ReflectionResult

from framework.utils.serialization import safe_json_loads
from framework.models.core_models import LLMParams
from framework.llm.openai_utils import convert_to_openai_messages
from framework.prompts.utils import format_conversation_history

from framework.logging.enhanced_logger import get_logger
logger = get_logger()


@tool(
    agent=MASTER_AGENT_NAME,
    tags=["reflection", "evaluation"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    description="Assess response adequacy and provide critique if needed"
)
async def reflection(
    response: str,
    original_query: str,
    conversation_history: Optional[List[Dict]] = None,
    agent_name: Optional[str] = None,
    **kwargs
) -> AsyncGenerator[ReflectionResult, None]:
    """
    Single LLM call to assess response adequacy and provide critique if inadequate.
    
    Returns:
    - adequate: boolean indicating if response is good enough
    - critique: string with specific issues (empty if adequate)
    """
    
    # Get agent for reflection configuration
    from main import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    # Note: Capability enable/disable settings only affect automatic execution in base_agent.py
    # When tools are called directly by LLM, they should always be available
    if not agent:
        yield {"error": "No agent available for reflection"}
        return
    
    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        normalized_history = convert_to_openai_messages(conversation_history)
        conversation_text = format_conversation_history(normalized_history[-5:])
    
    # Get reflection configuration
    reflection_config = agent.config.reflection_config
    llm_config = reflection_config.llm_config if reflection_config else {}
    
    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get('_context', {}).get('llm_config_override')
    if llm_config_override:
        logger.debug(f"Applying LLM config override to reflection: {llm_config_override}")
        llm_config.update(llm_config_override)
    
    # Ensure required keys exist by falling back to agent defaults when missing
    try:
        agent_llm_defaults = agent.config.llm_config or {}
    except Exception:
        agent_llm_defaults = {}
    if "model" not in llm_config and agent_llm_defaults.get("model"):
        llm_config["model"] = agent_llm_defaults["model"]
    if "temperature" not in llm_config and "temperature" in agent_llm_defaults:
        llm_config["temperature"] = agent_llm_defaults["temperature"]
    
    # Add response format for JSON parsing
    llm_config["response_format"] = {"type": "json_object"}
    
    # Get the proper reflection prompt
    from framework.prompts.system_prompts import DEFAULT_SELF_REFLECTION_PROMPT
    
    # Format the reflection prompt with actual content
    reflection_prompt = DEFAULT_SELF_REFLECTION_PROMPT.format(
        original_user_query=original_query,
        conversation_history_text=conversation_text,
        agent_answer=response
    )
    
    # Prepare LLM messages
    messages = [
        {"role": "system", "content": agent.system_prompt},
        {"role": "user", "content": reflection_prompt}
    ]
    
    # Create LLM call params for streaming
    params = LLMParams.from_config(
        config=llm_config,
        messages=messages,
        stream=True
    )
    
    # Single LLM call for assessment and critique with streaming enabled
    completion_stream = await agent.llm_service.create_chat_completion(
        messages=params.messages,
        model=params.model,
        temperature=params.temperature,
        response_format=params.response_format,
        stream=True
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
        "critique": ""
    }
    
    reflection_data = safe_json_loads(reflection_content, fallback=fallback_result, context="reflection_response")
    
    is_adequate = reflection_data.get("adequate", True)
    critique = reflection_data.get("critique", "")
    
    logger.info(f"Reflection assessment: adequate={is_adequate}, critique='{critique[:100] if critique else 'None'}...'")
    
    # Create standardized result using Pydantic model
    result = ReflectionResult(
        adequate=is_adequate,
        critique=critique
    )
    
    yield result