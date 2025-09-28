"""Capability-specific prompt blocks for features and behaviors."""

from framework.prompts.blocks.capabilities.data_analysis import DATA_ANALYSIS_WORKFLOW
from framework.prompts.blocks.capabilities.error_handling import ERROR_HANDLING
from framework.prompts.blocks.capabilities.memory_usage import MEMORY_USAGE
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

__all__ = [
    "UI_FORMATTING",
    "UI_STRATEGY",
    "UI",
    "DATA_ANALYSIS_WORKFLOW",
    "TOOL_GUIDANCE",
    "MEMORY_USAGE",
    "ERROR_HANDLING",
    "SALESFORCE_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "SOURCE_ATTRIBUTION",
]
