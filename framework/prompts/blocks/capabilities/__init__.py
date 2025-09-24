"""Capability-specific prompt blocks for features and behaviors."""

from .data_analysis import DATA_ANALYSIS_WORKFLOW
from .error_handling import ERROR_HANDLING
from .memory_usage import MEMORY_USAGE
from .salesforce_operations import SALESFORCE_OPERATIONS
from .source_attribution import SOURCE_ATTRIBUTION
from .structured_output_enforcement import (
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from .tool_guidance import TOOL_GUIDANCE
from .ui import UI
from .ui_formatting import UI_FORMATTING
from .ui_strategy import UI_STRATEGY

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
