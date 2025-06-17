"""
Reflection capability tool for agents.

Uses @tool decorator and ToolProgress streaming for consistent progress tracking.
Performs single LLM call to assess adequacy and provide critique if needed.
"""

import json
import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool

from framework.utils.serialization import cleanup_json_response
from framework.models.core_models import LLMParams
from framework.llm.openai_utils import convert_to_openai_messages
from framework.prompts.utils import format_conversation_history
from framework.streaming.tool_streaming import ToolProgress

from framework.streaming.enhanced_logger import get_logger
logger = get_logger()


@tool(
    agent="MasterAgent",
    tags=["reflection", "evaluation"],
    group="Global Capabilities",
    icon="mirror",
    description="Assess response adequacy and provide critique if needed"
)
async def reflection(
    response: str,
    original_query: str,
    conversation_history: Optional[List[Dict]] = None,
    agent_name: Optional[str] = None,
    **kwargs
) -> AsyncGenerator[Any, None]:
    """
    Single LLM call to assess response adequacy and provide critique if inadequate.
    
    Returns:
    - adequate: boolean indicating if response is good enough
    - critique: string with specific issues (empty if adequate)
    """
    
    # Extract framework-injected context parameters
    tool_call_id = kwargs.get('llm_tool_call_id', f"reflection_{uuid.uuid4().hex[:8]}")
    
    # Get agent and validate reflection is enabled
    from framework.registry import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    if not agent or not agent.config.enable_reflection:
        yield ToolProgress.fail(
            phase_id="validation",
            message="Reflection not enabled for this agent",
            execution_context=kwargs
        )
        return
    
    try:
        # Single phase: Assessment with optional critique
        yield ToolProgress.update(
            phase_id="assessment",
            message="Assessing response adequacy and generating critique if needed...",
            execution_context=kwargs,
            icon="mirror"
        )
        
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
        
        # Add response format for JSON parsing
        llm_config["response_format"] = {"type": "json_object"}
        
        # Get the proper reflection prompt
        from prompts import DEFAULT_SELF_REFLECTION_PROMPT
        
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
        
        # Collect streaming response
        reflection_content = ""
        async for chunk in completion_stream:
            if chunk.choices and chunk.choices[0].delta.content:
                reflection_content += chunk.choices[0].delta.content
        
        # Parse reflection result
        try:
            cleaned_json = cleanup_json_response(reflection_content)
            reflection_data = json.loads(cleaned_json)
            
            is_adequate = reflection_data.get("adequate", True)
            critique = reflection_data.get("critique", "")
            
            logger.info(f"Reflection assessment: adequate={is_adequate}, critique='{critique[:100] if critique else 'None'}...'")
            
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse reflection JSON: {e}")
            # Default to adequate if parsing fails
            is_adequate = True
            critique = ""
        
        # Create standardized result
        result = {
            "adequate": is_adequate,
            "critique": critique
        }
        
        # Complete progress
        yield ToolProgress.complete(
            phase_id="assessment",
            message="Assessment completed",
            execution_context=kwargs,
            icon="check-circle"
        )
        
        # Return natural result format - ToolExecutor will handle wrapping
        yield result
        
    except Exception as e:
        logger.error(f"Reflection tool error: {e}", exc_info=True)
        yield ToolProgress.fail(
            phase_id="error",
            message=f"Reflection failed: {str(e)}",
            execution_context=kwargs,
            error=str(e)
        )
        # Let the exception bubble up for ToolExecutor to handle
        raise