"""
Knowledge base context block.

Lists available knowledge bases and their descriptions for agent awareness.
"""

from __future__ import annotations

from config.settings import MAIN_AGENT_NAME
from framework.prompts.block_registry import prompt_block


@prompt_block(
    name="knowledge_bases",
    agent=MAIN_AGENT_NAME,
    tier="session",
    ttl=600,
)
async def build_kb_context_block() -> str:
    """Available knowledge bases and their descriptions."""
    from framework.prompts.blocks import get_knowledge_bases_context

    return await get_knowledge_bases_context() or ""
