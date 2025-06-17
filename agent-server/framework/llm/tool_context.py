"""
Tool Call Context Management

Simple utility for enriching tool calls with execution context using extended OpenAI format.
OpenAI API safely ignores extra fields like `_context`, so no cleaning needed.
"""

from typing import Dict, List, Any, Optional, TYPE_CHECKING
from framework.streaming.enhanced_logger import get_logger

# Avoid circular imports
if TYPE_CHECKING:
    from framework.tools.base_tool import BaseTool

logger = get_logger()


def _detect_tool_type(tool_name: str, agent_instance: Optional[Any] = None) -> str:
    """
    Detect if a tool is a sub-agent or regular tool.
    
    Args:
        tool_name: Name of the tool to check
        agent_instance: Optional agent instance to check tools from
        
    Returns:
        "sub_agent" if tool is a sub-agent, "regular" otherwise
    """
    try:
        # If agent instance provided, check its tool manager
        if agent_instance and hasattr(agent_instance, 'tool_manager'):
            tool_instance = agent_instance.tool_manager.get_tool(tool_name)
            if tool_instance:
                from framework.models.enums import CallType
                return "sub_agent" if tool_instance.callable_type == CallType.SUB_AGENT else "regular"
        
        # Fallback: check global agent registry for MasterAgent
        try:
            from framework.registry import agent_registry
            master_agent = agent_registry.get("MasterAgent")
            if master_agent and hasattr(master_agent, 'tool_manager'):
                tool_instance = master_agent.tool_manager.get_tool(tool_name)
                if tool_instance:
                    from framework.models.enums import CallType
                    return "sub_agent" if tool_instance.callable_type == CallType.SUB_AGENT else "regular"
        except ImportError:
            # Registry not available (e.g., during testing)
            pass
            
    except Exception as e:
        logger.debug(f"Could not detect tool type for '{tool_name}': {e}")
    
    # Default to regular tool if detection fails
    return "regular"


def enrich_tool_calls(
    tool_calls: List[Dict[str, Any]], 
    conversation_id: str,
    message_id: str,
    agent_call_id: str,
    parent_call_id: Optional[str] = None,
    execution_level: str = "master_agent",
    batch_id: Optional[str] = None,
    agent_instance: Optional[Any] = None
) -> List[Dict[str, Any]]:
    """
    Add execution context to all tool calls from LLM response.
    
    Args:
        tool_calls: List of OpenAI format tool calls
        conversation_id: ID of the conversation
        message_id: ID of the message
        agent_call_id: ID of the agent call
        parent_call_id: Optional parent call ID
        execution_level: Level of execution (master_agent, sub_agent)
        batch_id: Optional batch ID for grouping
        agent_instance: Optional agent instance for tool type detection
        
    Returns:
        List of enriched tool calls with _context field
    """
    enriched = []
    
    for tc in tool_calls:
        # Detect tool type for each individual tool call
        tool_name = tc.get("function", {}).get("name", "unknown")
        tool_type = _detect_tool_type(tool_name, agent_instance)
        
        # Preserve existing _context if present, and merge with new context
        existing_context = tc.get("_context", {})
        new_context = {
            "conversation_id": conversation_id,
            "message_id": message_id,
            "agent_call_id": agent_call_id,
            "parent_call_id": parent_call_id,
            "execution_level": execution_level,
            "tool_type": tool_type,  # Now properly detected!
            "batch_id": batch_id
        }
        
        # Merge existing context with new context (existing takes precedence for conflicts)
        merged_context = {**new_context, **existing_context}
        
        enriched.append({**tc, "_context": merged_context})
    
    # Log summary with tool type breakdown
    regular_count = sum(1 for tc in enriched if tc["_context"]["tool_type"] == "regular")
    sub_agent_count = sum(1 for tc in enriched if tc["_context"]["tool_type"] == "sub_agent")
    
    logger.debug(
        f"Enriched {len(tool_calls)} tool calls: {regular_count} regular tools, "
        f"{sub_agent_count} sub-agents"
    )
    
    return enriched 