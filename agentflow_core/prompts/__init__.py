"""
Prompt system for building agent system prompts.

All block metadata lives in the global PromptBlockRegistry (block_registry.py).
PromptBuilder consumes the registry to assemble prompts.

Core API (re-exported here):
    build_prompt, PromptBuilder — static prompt assembly
    get_agent_blocks — agent-to-blocks mapping

Everything else is imported from its specific submodule:
    framework.prompts.block_registry — block registration, @prompt_block
    framework.prompts.blocks — filesystem discovery bootstrap
    framework.utils.prompt_validation — input validation
    framework.context_aggregation — LLM input building with context tags and attachment rendering
    framework.knowledge.query_prompts — query rewriting and expansion
    framework.context.prompt_text — text utilities
"""

from agentflow_core.prompts.agent_blocks import get_agent_blocks
from agentflow_core.prompts.block_registry import PromptContext

# Imported for its side effects: discovers prompt content and imports artifact
# prompt registrations before any caller renders.
import agentflow_core.prompts.blocks  # noqa: F401
from agentflow_core.prompts.builder import PromptBuilder, build_prompt

__all__ = [
    "PromptBuilder",
    "PromptContext",
    "build_prompt",
    "get_agent_blocks",
]
