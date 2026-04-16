"""Capability-specific prompt blocks for features and behaviors."""

from framework.prompts.blocks.capabilities.action_guidance import ACTION_GUIDANCE
from framework.prompts.blocks.capabilities.crm_operations import CRM_OPERATIONS
from framework.prompts.blocks.capabilities.error_handling import ERROR_HANDLING
from framework.prompts.blocks.capabilities.structured_output_enforcement import (
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_structured_output_enforcement,
)
from framework.prompts.blocks.capabilities.sub_agent_context import SUB_AGENT_CONTEXT
from framework.prompts.blocks.capabilities.tool_guidance import TOOL_GUIDANCE
from framework.prompts.blocks.capabilities.ui import UI_CORE

__all__ = [
    "ACTION_GUIDANCE",
    "UI_CORE",
    "TOOL_GUIDANCE",
    "ERROR_HANDLING",
    "CRM_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_structured_output_enforcement",
    "SUB_AGENT_CONTEXT",
]
