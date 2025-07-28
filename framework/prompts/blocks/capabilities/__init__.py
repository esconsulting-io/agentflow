"""Capability-specific prompt blocks for features and behaviors."""

from .ui_formatting import UI_FORMATTING
from .data_analysis import DATA_ANALYSIS_WORKFLOW
from .tool_guidance import TOOL_GUIDANCE
from .error_handling import ERROR_HANDLING
from .salesforce_operations import SALESFORCE_OPERATIONS

__all__ = [
    "UI_FORMATTING",
    "DATA_ANALYSIS_WORKFLOW", 
    "TOOL_GUIDANCE",
    "ERROR_HANDLING",
    "SALESFORCE_OPERATIONS",
] 