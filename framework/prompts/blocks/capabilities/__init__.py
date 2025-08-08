"""Capability-specific prompt blocks for features and behaviors."""

from .ui_formatting import UI_FORMATTING
from .ui_strategy import UI_STRATEGY
from .ui import UI
from .data_analysis import DATA_ANALYSIS_WORKFLOW
from .tool_guidance import TOOL_GUIDANCE
from .tool_calling_strategy import TOOL_CALLING_STRATEGY
from .memory_usage import MEMORY_USAGE
from .error_handling import ERROR_HANDLING
from .salesforce_operations import SALESFORCE_OPERATIONS
from .structured_output_enforcement import STRUCTURED_OUTPUT_ENFORCEMENT, get_structured_output_enforcement
from .source_attribution import SOURCE_ATTRIBUTION

__all__ = [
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
] 