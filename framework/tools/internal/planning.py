"""
Planning capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
"""

import json
import uuid
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool, progress
from framework.utils.serialization import safe_json_loads
from framework.streaming.enhanced_logger import get_logger
from framework.models.core_models import LLMParams
from framework.llm.openai_utils import convert_to_openai_messages
from framework.prompts.utils import format_conversation_history

logger = get_logger()


@tool(
    agent="MasterAgent",
    tags=["planning", "capability"],
    group="Agent Capabilities",
    icon="queue_list",
    description="Generate a structured plan for complex queries with step-by-step breakdown"
)
async def planning(
    query: str,
    conversation_history: Optional[List[Dict]] = None,
    agent_name: Optional[str] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """Generate a structured plan for complex queries with detailed progress tracking."""
    
    # Get agent for planning configuration
    from framework.registry import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    # Note: Capability enable/disable settings only affect automatic execution in base_agent.py
    # When tools are called directly by LLM, they should always be available
    if not agent:
        yield {"error": "No agent available for planning"}
        return
    
    # Prepare conversation context
    conversation_text = ""
    if conversation_history:
        normalized_history = convert_to_openai_messages(conversation_history)
        conversation_text = format_conversation_history(normalized_history[-5:])  # Last 5 messages
    
    # Phase 1: Strategy Formulation
    for chunk in progress("Formulating planning strategy...", container="planning", icon="lightbulb"):
        yield chunk
    
    # Get planning configuration
    planning_config = agent.config.planning_config
    llm_config = planning_config.llm_config if planning_config else {}
    
    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get('_context', {}).get('llm_config_override')
    if llm_config_override:
        logger.debug(f"Applying LLM config override to planning: {llm_config_override}")
        llm_config.update(llm_config_override)
    
    # Add response format for JSON parsing
    llm_config["response_format"] = {"type": "json_object"}
    
    # Get prompt template
    from prompts.system_prompts import DEFAULT_PLANNING_PROMPT
    prompt_template = (planning_config.prompt_template 
                      if planning_config and planning_config.prompt_template 
                      else DEFAULT_PLANNING_PROMPT)
    
    # Prepare LLM messages
    system_prompt = agent.system_prompt
    planning_task_description = f"User Query to plan for:\n{query}\n\nConversation History:\n{conversation_text}"
    user_content = planning_task_description + "\n\n" + prompt_template
    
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
    
    # Stream and collect response
    response_content = ""
    async for chunk in completion_stream:
        if chunk.choices and chunk.choices[0].delta.content:
            response_content += chunk.choices[0].delta.content
    
    # Phase 2: Plan Validation
    for chunk in progress("Validating and structuring plan...", container="planning", icon="check-circle"):
        yield chunk
    
    # Parse and validate response
    logger.debug(f"Planning tool received response_content: '{response_content}'")
    
    # Use safe JSON parsing with fallback
    fallback_result = {
        "requires_plan": False,
        "plan_steps": [],
        "answer": f"Failed to parse planning response",
        "error": "JSON parsing failed"
    }
    
    plan_data = safe_json_loads(response_content, fallback=fallback_result, context="planning_response")
    
    if isinstance(plan_data, dict) and not plan_data.get("error"):
        result = {
            "requires_plan": plan_data.get("requires_plan", True),
            "plan_steps": plan_data.get("plan_steps", []),
            "answer": plan_data.get("answer", "")
        }
    else:
        result = plan_data  # Use the fallback result
    
    
    # Optimize plan steps (ensure they're properly formatted)
    if result["plan_steps"]:
        result["plan_steps"] = [
            step if isinstance(step, str) else str(step)
            for step in result["plan_steps"]
        ]

    # Yield the complete result as the final item for ToolExecutor
    yield result