"""
Prompt system for building agent system prompts.
"""

# Core building functions
from framework.prompts.builder import build_prompt, list_available_blocks, PromptBuilder

# Block content and categories
from framework.prompts.blocks import (
    BLOCKS,
    DYNAMIC_BLOCKS,
    BLOCK_CATEGORIES,
    get_block_category,
    ROLE,
    BACKGROUND,
    COMMUNICATION,
    INSTRUCTIONS,
    ANSWER_FORMAT,
    ERROR_HANDLING,
    TOOL_GUIDANCE,
    UI_FORMATTING,
    UI_STRATEGY,
    UI,
    SALESFORCE_OPERATIONS,
    SOURCE_ATTRIBUTION,
    STRUCTURED_OUTPUT_ENFORCEMENT,
    get_datetime_context,
    get_examples_context,
    get_custom_context,
    get_structured_output_enforcement,
    get_salesforce_mappings_context,
    get_salesforce_user_summary_context,
    get_salesforce_fiscal_quarters_context,
    get_salesforce_rep_hierarchy_context,
    get_salesforce_agent_context,
)

# Registry
from framework.prompts.registry import AGENT_BLOCKS, get_agent_blocks, list_agents

# Models
from framework.prompts.models import (
    PromptResult,
    PromptBlock,
    PromptContext,
    UserContext,
)

# Templates
from framework.prompts.templates import (
    PLANNING_PROMPT,
    REFLECTION_PROMPT,
    REFINEMENT_PROMPT,
    RETRIEVAL_CONTEXT_PROMPT,
    COMBINED_CONTEXT_PROMPT,
    QUERY_REWRITE_PROMPT,
)

# Formatters
from framework.prompts.formatters import (
    format_documents,
    format_file_attachments,
    format_file_documents,
    format_single_file_attachment,
)

# Utilities
from framework.prompts.utils import format_conversation_history, truncate_text, extract_text_from_content

# API functions (now in builder module)
from framework.prompts.builder import (
    list_prompt_blocks,
    build_prompt_preview,
    validate_prompt_configuration,
    get_block_details,
    get_agent_defaults,
)

__all__ = [
    # Core
    "build_prompt",
    "list_available_blocks",
    "PromptBuilder",
    # Blocks
    "BLOCKS",
    "DYNAMIC_BLOCKS",
    "BLOCK_CATEGORIES",
    "get_block_category",
    "ROLE",
    "BACKGROUND",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    "ERROR_HANDLING",
    "TOOL_GUIDANCE",
    "UI_FORMATTING",
    "UI_STRATEGY",
    "UI",
    "SALESFORCE_OPERATIONS",
    "SOURCE_ATTRIBUTION",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_structured_output_enforcement",
    "get_salesforce_mappings_context",
    "get_salesforce_user_summary_context",
    "get_salesforce_fiscal_quarters_context",
    "get_salesforce_rep_hierarchy_context",
    "get_salesforce_agent_context",
    # Registry
    "AGENT_BLOCKS",
    "get_agent_blocks",
    "list_agents",
    # Models
    "PromptResult",
    "PromptBlock",
    "PromptContext",
    "UserContext",
    # Templates
    "PLANNING_PROMPT",
    "REFLECTION_PROMPT",
    "REFINEMENT_PROMPT",
    "RETRIEVAL_CONTEXT_PROMPT",
    "COMBINED_CONTEXT_PROMPT",
    "QUERY_REWRITE_PROMPT",
    # Formatters
    "format_documents",
    "format_file_documents",
    "format_file_attachments",
    "format_single_file_attachment",
    # Utilities
    "format_conversation_history",
    "truncate_text",
    "extract_text_from_content",
    # API
    "list_prompt_blocks",
    "build_prompt_preview",
    "validate_prompt_configuration",
    "get_block_details",
    "get_agent_defaults",
]
