"""
Prompt system for building agent system prompts.

All block metadata lives in the global PromptBlockRegistry (block_registry.py).
PromptBuilder consumes the registry to assemble prompts.

Core API (re-exported here):
    build_prompt, PromptBuilder, PromptResult — static prompt assembly
    get_agent_blocks — agent-to-blocks mapping

Everything else is imported from its specific submodule:
    framework.prompts.block_registry — block registration, @prompt_block
    framework.prompts.blocks — filesystem discovery bootstrap
    framework.prompts.configuration — input validation
    framework.prompts.context_aggregation — LLM input building with context tags
    framework.prompts.formatters — document/file formatting
    framework.prompts.templates — reflection/refinement/query-rewrite templates
    framework.prompts.utils — text utilities
"""

from framework.prompts.agent_blocks import get_agent_blocks
from framework.prompts.block_registry import PromptContext

# Imported for its side effects: discovers prompt content and imports artifact
# prompt registrations before any caller renders.
import framework.prompts.blocks  # noqa: F401
from framework.prompts.builder import PromptBuilder, PromptResult, build_prompt
from framework.prompts.formatters import format_file_attachments
from framework.prompts.templates import QUERY_REWRITE_PROMPT, REFINEMENT_PROMPT
from framework.prompts.utils import format_conversation_history

__all__ = [
    "PromptBuilder",
    "PromptContext",
    "PromptResult",
    "QUERY_REWRITE_PROMPT",
    "REFINEMENT_PROMPT",
    "build_prompt",
    "format_conversation_history",
    "format_file_attachments",
    "get_agent_blocks",
]
