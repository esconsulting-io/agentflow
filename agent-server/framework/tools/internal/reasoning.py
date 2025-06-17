"""
Reasoning capability tool for agents.

Uses @tool decorator and ToolProgress streaming for consistent progress tracking.
"""

import json
import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool
from framework.utils.serialization import cleanup_json_response
from framework.streaming.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.llm.openai_utils import convert_to_openai_messages
from framework.prompts.utils import format_conversation_history
from framework.streaming.tool_streaming import ToolProgress

logger = get_logger()


@tool(
    agent="MasterAgent",
    tags=["reasoning", "capability"],
    group="Agent Capabilities",
    icon="brain",
    description="Perform step-by-step reasoning and analysis for complex problems"
)
async def reasoning(
    query: str,
    plan_steps: Optional[List[str]] = None,
    conversation_history: Optional[List[Dict]] = None,
    agent_name: Optional[str] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """Perform step-by-step reasoning and analysis with detailed progress tracking."""
    
    # Extract framework-injected context parameters (ToolExecutor handles execution_context)
    tool_call_id = kwargs.get('llm_tool_call_id', f"reasoning_{uuid.uuid4().hex[:8]}")
    
    # Get agent and validate reasoning is enabled
    from framework.registry import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    if not agent or not agent.config.enable_reasoning:
        yield ToolProgress.fail(
            phase_id="validation",
            message="Reasoning not enabled for this agent",
            execution_context=kwargs
        )
        return
    
    try:
        # Phase 1: Problem Analysis
        yield ToolProgress.update(
            phase_id="analysis",
            message="Analyzing the problem and context...",
            execution_context=kwargs,
            icon="magnifying-glass"
        )
        
        # Prepare conversation context
        conversation_text = ""
        if conversation_history:
            normalized_history = convert_to_openai_messages(conversation_history)
            conversation_text = format_conversation_history(normalized_history[-5:])
        
        # Phase 2: Context Integration
        yield ToolProgress.update(
            phase_id="integration",
            message="Integrating plan steps and conversation context...",
            execution_context=kwargs,
            icon="puzzle-piece"
        )
        
        # Get reasoning configuration
        reasoning_config = agent.config.reasoning_config
        llm_config = reasoning_config.llm_config if reasoning_config else {}
        
        # Apply LLM config override from tool context if provided
        llm_config_override = kwargs.get('_context', {}).get('llm_config_override')
        if llm_config_override:
            logger.debug(f"Applying LLM config override to reasoning: {llm_config_override}")
            llm_config.update(llm_config_override)
        
        # Add response format for JSON parsing
        llm_config["response_format"] = {"type": "json_object"}
        
        # Get prompt template
        from prompts import DEFAULT_REASONING_PROMPT
        prompt_template = (reasoning_config.prompt_template 
                          if reasoning_config and reasoning_config.prompt_template 
                          else DEFAULT_REASONING_PROMPT)
        
        # Phase 3: Step-by-Step Reasoning
        yield ToolProgress.update(
            phase_id="reasoning",
            message="Performing step-by-step reasoning...",
            execution_context=kwargs,
            icon="brain"
        )
        
        # Prepare LLM messages
        system_prompt = agent.system_prompt
        plan_context = ""
        if plan_steps:
            plan_context = f"\\n\\nPlan Steps to consider:\\n" + "\\n".join([f"{i+1}. {step}" for i, step in enumerate(plan_steps)])
        
        reasoning_task_description = f"User Query to reason about:\\n{query}\\n\\nConversation History:\\n{conversation_text}{plan_context}"
        user_content = reasoning_task_description + "\\n\\n" + prompt_template
        
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ]
        
        # Create LLM call params for streaming
        params = LLMParams.from_config(
            config=llm_config,
            messages=messages,
            stream=True
        )
        
        # Call LLM service with streaming enabled
        completion_stream = await agent.llm_service.create_chat_completion(
            messages=params.messages,
            model=params.model,
            temperature=params.temperature,
            response_format=params.response_format,
            stream=True
        )
        
        # Collect streaming response
        response_content = ""
        async for chunk in completion_stream:
            if chunk.choices and chunk.choices[0].delta.content:
                response_content += chunk.choices[0].delta.content
        
        # Phase 4: Solution Synthesis
        yield ToolProgress.update(
            phase_id="synthesis",
            message="Synthesizing reasoning results...",
            execution_context=kwargs,
            icon="beaker"
        )
        
        # Parse and validate response
        try:
            cleaned_json = cleanup_json_response(response_content)
            reasoning_data = json.loads(cleaned_json)
            
            result = {
                "reasoning_steps": reasoning_data.get("reasoning_steps", []),
                "key_insights": reasoning_data.get("key_insights", []),
                "conclusions": reasoning_data.get("conclusions", ""),
                "confidence_level": reasoning_data.get("confidence_level", 0.5)
            }
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse reasoning JSON: {e}")
            result = {
                "reasoning_steps": [],
                "key_insights": [],
                "conclusions": f"Failed to parse reasoning response: {e}",
                "confidence_level": 0.0,
                "error": str(e)
            }
        
        # Complete progress
        yield ToolProgress.complete(
            phase_id="synthesis",
            message=f"Reasoning completed - {'Generated analysis' if result['reasoning_steps'] else 'No reasoning needed'}",
            execution_context=kwargs,
            icon="check-circle"
        )
        
        # Return natural result format - ToolExecutor will handle wrapping
        yield result
        
    except Exception as e:
        logger.error(f"Reasoning tool error: {e}", exc_info=True)
        yield ToolProgress.fail(
            phase_id="error",
            message=f"Reasoning failed: {str(e)}",
            execution_context=kwargs,
            error=str(e)
        )
        # Let the exception bubble up for ToolExecutor to handle
        raise 