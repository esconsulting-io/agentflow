"""Utility functions for prompt formatting and manipulation."""

from typing import Any


def format_conversation_history(history: list[dict[str, Any]]) -> str:
    """Format conversation history for prompts.

    Args:
        history: List of message dictionaries with 'role' and 'content' keys

    Returns:
        Formatted conversation history string
    """
    formatted_lines = []
    for msg in history:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")

        # Handle assistant messages with tool calls
        if role == "assistant" and msg.get("tool_calls"):
            tool_calls = msg["tool_calls"]
            if content:
                formatted_lines.append(f"{role.upper()}: {content}")

            # Add tool call information
            for tool_call in tool_calls:
                tool_name = tool_call.get("function", {}).get("name", "unknown_tool")
                tool_args = tool_call.get("function", {}).get("arguments", "{}")
                formatted_lines.append(
                    f"{role.upper()}: Called tool '{tool_name}' with arguments: {tool_args}"
                )

        # Handle tool result messages
        elif role == "tool":
            tool_call_id = msg.get("tool_call_id", "unknown")
            formatted_lines.append(
                f"{role.upper()} (call_id: {tool_call_id}): {content}"
            )

        # Handle regular messages
        else:
            formatted_lines.append(f"{role.upper()}: {content}")

    return "\n".join(formatted_lines)
