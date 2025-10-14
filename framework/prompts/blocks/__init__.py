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

from framework.prompts.blocks.capabilities import *
from framework.prompts.blocks.context import *
from framework.prompts.blocks.core import *
from framework.prompts.blocks.execution import *

__all__ = [
    # Core blocks
    "ROLE",
    "BACKGROUND",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    # Capability blocks
    "UI_FORMATTING",
    "UI_STRATEGY",
    "UI",
    "DATA_ANALYSIS_WORKFLOW",
    "TOOL_GUIDANCE",
    "ERROR_HANDLING",
    "SALESFORCE_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "SOURCE_ATTRIBUTION",
    # Execution blocks
    "PLANNING_PROMPT",
    "REFLECTION_PROMPT",
    # Context blocks
    "SALESFORCE_AGENT_CONTEXT",
    "get_salesforce_agent_context",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
]
