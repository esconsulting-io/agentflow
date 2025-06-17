"""Utility functions for prompt formatting and manipulation."""

from typing import List, Dict, Any


def format_conversation_history(history: List[Dict[str, Any]]) -> str:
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
        formatted_lines.append(f"{role.upper()}: {content}")
    return "\n".join(formatted_lines) 