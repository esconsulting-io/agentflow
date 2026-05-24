"""
Utility functions for prompt building.
"""

from html import escape
from typing import Any


def xml_attr(value: Any) -> str:
    """Escape a value for use as a model-visible XML-like attribute.

    Drops newlines (collapsed to spaces), strips surrounding whitespace, and
    HTML-escapes quotes/ampersands so the rendered attribute round-trips
    through XML parsers.

    ``None`` renders as the empty string. Other falsy primitives — ``False``,
    ``0``, ``0.0`` — render via ``str(value)`` (``"False"`` / ``"0"`` / ``"0.0"``).
    Silently substituting those for ``""`` would lose meaningful state on
    context attributes (e.g. ``active="False"``, ``count="0"``).
    """
    if value is None:
        return ""
    return escape(str(value).replace("\n", " ").strip(), quote=True)


def format_conversation_history(messages: list[dict[str, Any]], max_messages: int = 10) -> str:
    """
    Format conversation history for inclusion in prompts.

    Args:
        messages: List of message dictionaries with 'role' and 'content' keys.
        max_messages: Maximum number of messages to include.

    Returns:
        Formatted string representation of the conversation.
    """
    if not messages:
        return ""

    # Take the last N messages
    recent = messages[-max_messages:] if len(messages) > max_messages else messages

    lines = []
    for msg in recent:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")

        # Handle different content formats
        if isinstance(content, list):
            # Multi-part content (e.g., with images)
            text_parts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    text_parts.append(part.get("text", ""))
                elif isinstance(part, str):
                    text_parts.append(part)
            content = " ".join(text_parts)

        # Truncate very long messages
        if len(content) > 500:
            content = content[:500] + "..."

        # Format based on role
        if role == "user":
            lines.append(f"User: {content}")
        elif role == "assistant":
            lines.append(f"Assistant: {content}")
        elif role == "system":
            lines.append(f"[System]: {content}")
        elif role == "tool":
            tool_name = msg.get("name", "tool")
            lines.append(f"[Tool {tool_name}]: {content[:200]}...")
        else:
            lines.append(f"{role}: {content}")

    return "\n".join(lines)


__all__ = [
    "format_conversation_history",
    "xml_attr",
]
