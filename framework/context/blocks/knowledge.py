"""
Knowledge base context block.

Lists available knowledge bases and their descriptions for agent awareness.
"""

from __future__ import annotations

from config.settings import MASTER_AGENT_NAME
from framework.context.engine import context_block
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@context_block(
    agent=MASTER_AGENT_NAME,
    name="knowledge_bases",
)
async def build_kb_context_block() -> str:
    """Available knowledge bases and their descriptions."""
    try:
        from framework.prompts.blocks import get_knowledge_bases_context

        return await get_knowledge_bases_context() or ""
    except Exception as e:
        logger.warning("Failed to build knowledge bases context block: %s", e)
        return ""
