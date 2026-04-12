"""
Prompt system for building agent system prompts.

All block metadata lives in the global PromptBlockRegistry (block_registry.py).
PromptBuilder consumes the registry to assemble prompts.
"""

# Block constants (for direct import where needed)
from framework.prompts.blocks import (
    ANSWER_FORMAT,
    COMMUNICATION,
    CONSTITUTION,
    CRM_OPERATIONS,
    ERROR_HANDLING,
    INSTRUCTIONS,
    ROLE,
    STRUCTURED_OUTPUT_ENFORCEMENT,
    TOOL_GUIDANCE,
    UI,
    get_block_category,
    get_custom_context,
    get_datetime_context,
    get_examples_context,
    get_structured_output_enforcement,
)

# API functions (now in builder module)
from framework.prompts.builder import (
    PromptBuilder,
    build_prompt,
    build_prompt_preview,
    get_agent_defaults,
    get_block_details,
    list_available_blocks,
    list_prompt_blocks,
    validate_prompt_configuration,
)

# Formatters
from framework.prompts.formatters import (
    format_documents,
    format_file_attachments,
    format_file_documents,
    format_single_file_attachment,
)

# Models
from framework.prompts.models import (
    PromptBlock,
    PromptContext,
    PromptResult,
    UserContext,
)

# Registry
from framework.prompts.registry import AGENT_BLOCKS, get_agent_blocks, list_agents

# Templates
from framework.prompts.templates import (
    COMBINED_CONTEXT_PROMPT,
    PLANNING_PROMPT,
    QUERY_REWRITE_PROMPT,
    REFINEMENT_PROMPT,
    REFLECTION_PROMPT,
    RETRIEVAL_CONTEXT_PROMPT,
)

# Utilities
from framework.prompts.utils import extract_text_from_content, format_conversation_history, truncate_text

__all__ = [
    # Core
    "build_prompt",
    "list_available_blocks",
    "PromptBuilder",
    # Blocks
    "get_block_category",
    "ROLE",
    "CONSTITUTION",
    "COMMUNICATION",
    "INSTRUCTIONS",
    "ANSWER_FORMAT",
    "ERROR_HANDLING",
    "TOOL_GUIDANCE",
    "UI",
    "CRM_OPERATIONS",
    "STRUCTURED_OUTPUT_ENFORCEMENT",
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_structured_output_enforcement",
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
