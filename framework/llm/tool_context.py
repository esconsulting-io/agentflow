"""
Tool Call Context Management

Simple utility for enriching tool calls with execution context using extended OpenAI format.
OpenAI API safely ignores extra fields like `_context`, so no cleaning needed.
"""

from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType

logger = get_logger()


def _detect_tool_type(tool_name: str, agent_instance: Any | None = None) -> str:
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
        if agent_instance and hasattr(agent_instance, "tool_manager"):
            tool_instance = agent_instance.tool_manager.get_tool(tool_name)
            if tool_instance:
                return "sub_agent" if tool_instance.role == ExecutionType.SUB_AGENT else "regular"

        # Fallback: check global agent registry for MasterAgent
        try:
            from app.endpoints.shared import get_agent_registry
            import asyncio

            registry = get_agent_registry()
            # Try to get MasterAgent - need to handle async
            try:
                loop = asyncio.get_running_loop()
                # In an event loop - cannot use asyncio.run()
                # Skip registry check and return default
                pass
            except RuntimeError:
                # No event loop - safe to use asyncio.run()
                master_agent = asyncio.run(registry.get_by_name("MasterAgent"))
                if master_agent and hasattr(master_agent, "tool_manager"):
                    tool_instance = master_agent.tool_manager.get_tool(tool_name)
                    if tool_instance:
                        return "sub_agent" if tool_instance.role == ExecutionType.SUB_AGENT else "regular"
        except Exception:
            # Registry not available (e.g., during testing)
            pass

    except Exception as e:
        logger.debug(f"Could not detect tool type for '{tool_name}': {e}")

    # Default to regular tool if detection fails
    return "regular"


def enrich_tool_calls(
    tool_calls: list[dict[str, Any]],
    conversation_id: str,
    message_id: str,
    agent_call_id: str,
    parent_call_id: str | None = None,
    execution_level: str = "master_agent",
    batch_id: str | None = None,
    agent_instance: Any | None = None,
) -> list[dict[str, Any]]:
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
            "batch_id": batch_id,
        }

        # Merge existing context with new context (existing takes precedence for conflicts)
        merged_context = {**new_context, **existing_context}

        enriched.append({**tc, "_context": merged_context})

    # Log summary with tool type breakdown
    regular_count = sum(1 for tc in enriched if tc["_context"]["tool_type"] == "regular")
    sub_agent_count = sum(1 for tc in enriched if tc["_context"]["tool_type"] == "sub_agent")

    logger.debug(
        f"Enriched {len(tool_calls)} tool calls: {regular_count} regular tools, " f"{sub_agent_count} sub-agents"
    )

    return enriched
