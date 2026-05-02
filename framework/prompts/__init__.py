"""
Prompt system for building agent system prompts.

All block metadata lives in the global PromptBlockRegistry (block_registry.py).
PromptBuilder consumes the registry to assemble prompts.

Core API (re-exported here):
    build_prompt, PromptBuilder — prompt assembly
    get_agent_blocks, list_agents — agent-to-blocks mapping
    PromptResult, PromptBlock — data models

Everything else should be imported from its specific submodule:
    framework.prompts.block_registry — block registration, @prompt_block
    framework.prompts.blocks — block constants (ROLE, COMMUNICATION, etc.)
    framework.prompts.configuration — input normalization
    framework.prompts.context_aggregation — LLM input building with context tags
    framework.prompts.formatters — document/file formatting
    framework.prompts.templates — planning/reflection/retrieval templates
    framework.prompts.utils — text utilities
"""

# Import blocks module for its registration side effects — all static/sync blocks
# are registered in the global PromptBlockRegistry when blocks/__init__.py loads.
# Core API — the things most callers need
from framework.prompts.agent_blocks import get_agent_blocks, list_agents
from framework.prompts.block_registry import PromptContext
import framework.prompts.blocks  # noqa: F401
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
from framework.prompts.formatters import (
    format_documents,
    format_file_attachments,
    format_file_documents,
    format_single_file_attachment,
)
from framework.prompts.models import (
    PromptBlock,
    PromptResult,
    UserContext,
)
from framework.prompts.templates import (
    COMBINED_CONTEXT_PROMPT,
    PLANNING_PROMPT,
    QUERY_REWRITE_PROMPT,
    REFINEMENT_PROMPT,
    REFLECTION_PROMPT,
    RETRIEVAL_CONTEXT_PROMPT,
)
from framework.prompts.utils import extract_text_from_content, format_conversation_history, truncate_text

__all__ = [
    # Core
    "build_prompt",
    "PromptBuilder",
    "get_agent_blocks",
    "list_agents",
    "PromptResult",
    "PromptBlock",
    # API
    "list_available_blocks",
    "list_prompt_blocks",
    "build_prompt_preview",
    "validate_prompt_configuration",
    "get_block_details",
    "get_agent_defaults",
    # Models
    "PromptContext",
    "UserContext",
    # Formatters (used by vision module)
    "format_documents",
    "format_file_documents",
    "format_file_attachments",
    "format_single_file_attachment",
    # Templates (used by agent capabilities)
    "PLANNING_PROMPT",
    "REFLECTION_PROMPT",
    "REFINEMENT_PROMPT",
    "RETRIEVAL_CONTEXT_PROMPT",
    "COMBINED_CONTEXT_PROMPT",
    "QUERY_REWRITE_PROMPT",
    # Utilities
    "format_conversation_history",
    "truncate_text",
    "extract_text_from_content",
]
