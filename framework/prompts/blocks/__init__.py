"""
Prompt blocks for agent system prompts.

Contains modular prompt blocks that can be composed to create system prompts.
"""

from typing import Any

# Core blocks
from framework.prompts.blocks.core import (
    ROLE,
    BACKGROUND,
    COMMUNICATION,
    INSTRUCTIONS,
    ANSWER_FORMAT,
)

# Capability blocks
from framework.prompts.blocks.capabilities.capabilities_summary import CAPABILITIES
from framework.prompts.blocks.capabilities.error_handling import ERROR_HANDLING
from framework.prompts.blocks.capabilities.salesforce_operations import SALESFORCE_OPERATIONS
from framework.prompts.blocks.capabilities.source_attribution import SOURCE_ATTRIBUTION
from framework.prompts.blocks.capabilities.structured_output_enforcement import (
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.capabilities.tool_guidance import TOOL_GUIDANCE
from framework.prompts.blocks.capabilities.ui import UI
from framework.prompts.blocks.capabilities.ui_formatting import UI_FORMATTING
from framework.prompts.blocks.capabilities.ui_strategy import UI_STRATEGY

# Context blocks (dynamic)
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.examples import get_examples_context
from framework.prompts.blocks.context.salesforce import (
    get_salesforce_agent_context,
    get_salesforce_mappings_context,
    get_salesforce_user_summary_context,
    get_salesforce_fiscal_quarters_context,
    get_salesforce_rep_hierarchy_context,
)

# Block dictionaries for easy lookup
BLOCKS: dict[str, str] = {
    "role": ROLE,
    "background": BACKGROUND,
    "communication": COMMUNICATION,
    "instructions": INSTRUCTIONS,
    "answer_format": ANSWER_FORMAT,
    "capabilities": CAPABILITIES,
    "error_handling": ERROR_HANDLING,
    "tool_guidance": TOOL_GUIDANCE,
    "ui_formatting": UI_FORMATTING,
    "ui_strategy": UI_STRATEGY,
    "ui": UI,
    "salesforce_operations": SALESFORCE_OPERATIONS,
    "source_attribution": SOURCE_ATTRIBUTION,
    "structured_output_enforcement": STRUCTURED_OUTPUT_ENFORCEMENT,
}

DYNAMIC_BLOCKS: dict[str, Any] = {
    "datetime": get_datetime_context,
    "examples": get_examples_context,
    "custom": get_custom_context,
    "salesforce_mappings": get_salesforce_mappings_context,
    "salesforce_user_summary": get_salesforce_user_summary_context,
    "salesforce_fiscal_quarters": get_salesforce_fiscal_quarters_context,
    "salesforce_rep_hierarchy": get_salesforce_rep_hierarchy_context,
    "salesforce_context": get_salesforce_agent_context,
}

__all__ = [
    "BLOCKS",
    "DYNAMIC_BLOCKS",
    "ROLE",
    "BACKGROUND",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    "CAPABILITIES",
    "ERROR_HANDLING",
    "TOOL_GUIDANCE",
    "UI_FORMATTING",
    "UI_STRATEGY",
    "UI",
    "SALESFORCE_OPERATIONS",
    "SOURCE_ATTRIBUTION",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_salesforce_agent_context",
    "get_salesforce_mappings_context",
    "get_salesforce_user_summary_context",
    "get_salesforce_fiscal_quarters_context",
    "get_salesforce_rep_hierarchy_context",
]
