"""
Prompt Blocks Package

This package contains modular prompt blocks that can be composed together
to create system prompts for different agent types.

Blocks are organized by category:
- core: Fundamental agent identity and background blocks
- capabilities: Feature-specific instruction blocks 
- execution: Specialized prompts for planning, reasoning, etc.
- context: Dynamic content blocks for context injection
- personas: Industry and role-specific persona blocks
"""

from .core import *
from .capabilities import *
from .execution import *
from .context import *
from .personas import *

__all__ = [
    # Core blocks
    "ROLE",
    "BACKGROUND", 
    "IDENTITY",
    "get_identity",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    
    # Capability blocks
    "UI_FORMATTING",
    "UI_STRATEGY",
    "UI",
    "DATA_ANALYSIS_WORKFLOW",
    "TOOL_GUIDANCE",
    "TOOL_CALLING_STRATEGY",
    "MEMORY_USAGE",
    "ERROR_HANDLING",
    "SALESFORCE_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "SOURCE_ATTRIBUTION",
    
    # Execution blocks
    "PLANNING_PROMPT",
    "REASONING_PROMPT", 
    "REFLECTION_PROMPT",
    "THINKING_PROCESS",
    "SELF_REVIEW",
    "SPECULATIVE_PARALLEL_CALLS",
    "EXPLORER_OVERDRIVE",
    
    # Context blocks
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    
    # Persona blocks
    "CUSTOMER_SUCCESS_MANAGER",
] 