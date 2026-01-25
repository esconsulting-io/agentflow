"""
Utility functions for prompt building.
"""

from typing import Any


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


def truncate_text(text: str, max_length: int = 1000, suffix: str = "...") -> str:
    """
    Truncate text to a maximum length.
    
    Args:
        text: Text to truncate.
        max_length: Maximum length (including suffix).
        suffix: Suffix to append when truncated.
    
    Returns:
        Truncated text.
    """
    if len(text) <= max_length:
        return text
    return text[:max_length - len(suffix)] + suffix


def extract_text_from_content(content: Any) -> str:
    """
    Extract plain text from various content formats.
    
    Args:
        content: Content that may be a string, list, or dict.
    
    Returns:
        Plain text string.
    """
    if isinstance(content, str):
        return content
    
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(item.get("text", ""))
        return " ".join(parts)
    
    if isinstance(content, dict):
        if content.get("type") == "text":
            return content.get("text", "")
        return str(content)
    
    return str(content) if content else ""


__all__ = [
    "format_conversation_history",
    "truncate_text",
    "extract_text_from_content",
]



