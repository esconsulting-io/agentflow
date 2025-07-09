"""
Planning capability tool for agents.

Uses @tool decorator and new progress() helper for clean progress tracking.
"""

import json
import uuid
import re
from typing import Optional, List, Dict, Any, AsyncGenerator

from framework import tool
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
    
    # Get planning configuration
    planning_config = agent.config.planning_config
    llm_config = planning_config.llm_config if planning_config else agent.llm_config
    
    # Apply LLM config override from tool context if provided
    llm_config_override = kwargs.get('_context', {}).get('llm_config_override')
    if llm_config_override:
        logger.debug(f"Applying LLM config override to planning: {llm_config_override}")
        llm_config.update(llm_config_override)
    
    # Add response format for JSON parsing
    llm_config["response_format"] = {"type": "json_object"}
    
    # Get prompt template
    from framework.prompts.system_prompts import DEFAULT_PLANNING_PROMPT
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
    
    # Stream and collect response with intelligent content extraction
    response_content = ""
    scenario_detected = False
    requires_plan = None
    streamed_content = ""
    
    try:
        if completion_stream is not None:
            async for chunk in completion_stream:  # type: ignore
                if chunk.choices and chunk.choices[0].delta.content:
                    chunk_content = chunk.choices[0].delta.content
                    response_content += chunk_content
                    
                    # Try to detect scenario if not already detected
                    if not scenario_detected:
                        # Look for requires_plan field in the accumulated JSON
                        requires_plan_match = re.search(r'"requires_plan":\s*(true|false)', response_content)
                        if requires_plan_match:
                            requires_plan = requires_plan_match.group(1) == 'true'
                            scenario_detected = True
                            logger.debug(f"Planning scenario detected: requires_plan={requires_plan}")
                    
                    # If scenario detected, extract and stream relevant content
                    if scenario_detected:
                        if requires_plan:
                            # For plan scenario, stream plan content as it arrives
                            if '"plan_steps"' in response_content:
                                # Try to extract current plan content, even if incomplete
                                plan_start = response_content.find('"plan_steps"')
                                if plan_start != -1:
                                    # Find the start of the array
                                    array_start = response_content.find('[', plan_start)
                                    if array_start != -1:
                                        # Extract everything after the opening bracket
                                        current_plan_content = response_content[array_start + 1:]
                                        # Clean up by removing quotes and JSON formatting
                                        cleaned_content = current_plan_content.replace('"', '').replace('\\n', '\n')
                                        # Remove JSON closing elements if they exist
                                        cleaned_content = re.sub(r'\]\s*,\s*"answer".*', '', cleaned_content)
                                        cleaned_content = re.sub(r'\]\s*,?\s*"?\w*"?\s*:\s*[}\]]*$', '', cleaned_content)
                                        cleaned_content = cleaned_content.strip()
                                        
                                        # Stream only the new part
                                        if len(cleaned_content) > len(streamed_content):
                                            new_content = cleaned_content[len(streamed_content):]
                                            streamed_content = cleaned_content
                                            if new_content.strip():
                                                # Yield the streaming content - Tool class will wrap in Event.delta()
                                                yield new_content
                        else:
                            # Extract answer content as it streams in
                            answer_match = re.search(r'"answer":\s*"((?:[^"\\]|\\.)*)(?:"|\Z)', response_content, re.DOTALL)
                            if answer_match:
                                full_answer_content = answer_match.group(1)
                                # Clean up escape sequences
                                cleaned_answer = full_answer_content.replace('\\"', '"').replace('\\n', '\n').strip()
                                
                                # Stream only the new part
                                if len(cleaned_answer) > len(streamed_content):
                                    new_content = cleaned_answer[len(streamed_content):]
                                    streamed_content = cleaned_answer
                                    if new_content.strip():
                                        # Yield the streaming content - Tool class will wrap in Event.delta()
                                        yield new_content
                    # Note: We don't stream raw chunks before scenario detection
                    # This prevents exposing JSON structure to the UI
                    
    except Exception as e:
        logger.error(f"Error streaming planning response: {e}")
        response_content = ""
