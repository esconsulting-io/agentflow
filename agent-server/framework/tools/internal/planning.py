"""
Planning capability tool for agents.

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
    tags=["planning", "capability"],
    group="Agent Capabilities",
    icon="list",
    description="Generate a structured plan for complex queries with step-by-step breakdown"
)
async def planning(
    query: str,
    conversation_history: Optional[List[Dict]] = None,
    agent_name: Optional[str] = None,
    **kwargs  # Framework-injected context
) -> AsyncGenerator[Any, None]:
    """Generate a structured plan for complex queries with detailed progress tracking."""
    
    # Extract framework-injected context parameters
    tool_call_id = kwargs.get('llm_tool_call_id', f"planning_{uuid.uuid4().hex[:8]}")
    
    # Get agent and validate planning is enabled
    from framework.registry import agent_registry
    agent = agent_registry.get(agent_name) if agent_name else None
    
    if not agent or not agent.config.enable_planning:
        yield ToolProgress.fail(
            phase_id="validation",
            message="Planning not enabled for this agent",
            execution_context=kwargs
        )
        return
    
    try:
        # Phase 1: Context Analysis
        yield ToolProgress.update(
            phase_id="analysis",
            message="Analyzing user query and conversation context...",
            execution_context=kwargs,
            icon="magnifying-glass"
        )
        
        # Prepare conversation context
        conversation_text = ""
        if conversation_history:
            normalized_history = convert_to_openai_messages(conversation_history)
            conversation_text = format_conversation_history(normalized_history[-5:])  # Last 5 messages
        
        # Phase 2: Strategy Formulation
        yield ToolProgress.update(
            phase_id="strategy",
            message="Formulating planning strategy...",
            execution_context=kwargs,
            icon="lightbulb"
        )
        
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
        from prompts import DEFAULT_PLANNING_PROMPT
        prompt_template = (planning_config.prompt_template 
                          if planning_config and planning_config.prompt_template 
                          else DEFAULT_PLANNING_PROMPT)
        
        # Phase 3: LLM Planning
        yield ToolProgress.update(
            phase_id="generation",
            message="Generating plan using LLM...",
            execution_context=kwargs,
            icon="robot"
        )
        
        # Prepare LLM messages
        system_prompt = agent.system_prompt
        planning_task_description = f"User Query to plan for:\\n{query}\\n\\nConversation History:\\n{conversation_text}"
        user_content = planning_task_description + "\\n\\n" + prompt_template
        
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
        
        # Phase 4: Plan Validation
        yield ToolProgress.update(
            phase_id="validation",
            message="Validating and structuring plan...",
            execution_context=kwargs,
            icon="check-circle"
        )
        
        # Parse and validate response
        try:
            logger.debug(f"Planning tool received response_content: '{response_content}'")
            cleaned_json = cleanup_json_response(response_content)
            logger.debug(f"Planning tool cleaned_json: '{cleaned_json}'")
            plan_data = json.loads(cleaned_json)
            
            result = {
                "requires_plan": plan_data.get("requires_plan", True),
                "thoughts": plan_data.get("thoughts", ""),
                "plan_steps": plan_data.get("plan", [])
            }
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse planning JSON: {e}")
            result = {
                "requires_plan": False,
                "thoughts": f"Failed to parse planning response: {e}",
                "plan_steps": [],
                "error": str(e)
            }
        
        # Phase 5: Plan Optimization
        yield ToolProgress.update(
            phase_id="optimization",
            message="Optimizing plan structure...",
            execution_context=kwargs,
            icon="cog"
        )
        
        # Optimize plan steps (ensure they're properly formatted)
        if result["plan_steps"]:
            result["plan_steps"] = [
                step if isinstance(step, str) else str(step)
                for step in result["plan_steps"]
            ]
        
        # Complete progress
        yield ToolProgress.complete(
            phase_id="optimization",
            message=f"Planning completed - {'Generated plan' if result['requires_plan'] and result['plan_steps'] else 'No plan needed'}",
            execution_context=kwargs,
            icon="check-circle"
        )
        
        # Return natural result format - ToolExecutor will handle wrapping
        yield result
        
    except Exception as e:
        logger.error(f"Planning tool error: {e}", exc_info=True)
        yield ToolProgress.fail(
            phase_id="error",
            message=f"Planning failed: {str(e)}",
            execution_context=kwargs,
            error=str(e)
        )
        # Let the exception bubble up for ToolExecutor to handle 