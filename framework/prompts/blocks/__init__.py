"""
Prompt Blocks Package

This package contains modular prompt blocks that can be composed together
to create system prompts for different agent types.

Blocks are organized by category:
- core: Fundamental agent identity and background blocks
- capabilities: Feature-specific instruction blocks 
- execution: Specialized prompts for planning, reasoning, etc.
- context: Dynamic content blocks for context injection
"""

from .core import *
from .capabilities import *
from .execution import *
from .context import *

__all__ = [
    # Core blocks
    "ROLE",
    "BACKGROUND", 
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    
    # Capability blocks
    "UI_FORMATTING",
    "DATA_ANALYSIS_WORKFLOW",
    "TOOL_GUIDANCE",
    "ERROR_HANDLING",
    
    # Execution blocks
    "PLANNING_PROMPT",
    "REASONING_PROMPT", 
    "REFLECTION_PROMPT",
    
    # Context blocks
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
] 