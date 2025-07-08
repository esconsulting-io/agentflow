"""
Tool utilities for consistent tool call building and management.

This module provides utilities to eliminate duplication in tool call building
and ensure consistent OpenAI tool call structure across the codebase.
"""

import uuid
import json
from typing import Dict, Any, Optional

from .serialization import json_serialize_fallback


def build_tool_call(
    tool_name: str, 
    arguments: Dict[str, Any], 
    call_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Build a standard OpenAI tool call structure.
    
    This utility eliminates duplication across the codebase where tool calls
    are built in multiple places with the same pattern.
    
    Args:
        tool_name: Name of the tool to call
        arguments: Dictionary of arguments to pass to the tool
        call_id: Optional custom call ID (generates one if not provided)
        
    Returns:
        Standard OpenAI tool call dictionary structure
        
    Example:
        >>> build_tool_call("planning", {"query": "What is AI?", "agent_name": "MasterAgent"})
        {
            "id": "planning_a1b2c3d4",
            "type": "function",
            "function": {
                "name": "planning",
                "arguments": '{"query": "What is AI?", "agent_name": "MasterAgent"}'
            }
        }
    """
    return {
        "id": call_id or f"{tool_name}_{uuid.uuid4().hex[:8]}",
        "type": "function",
        "function": {
            "name": tool_name,
            "arguments": json.dumps(arguments, default=json_serialize_fallback)
        }
    } 