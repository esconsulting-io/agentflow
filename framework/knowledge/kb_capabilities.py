"""Knowledge-base tool names and the existing KB convergence entry point."""

from collections.abc import Collection
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

KB_CAPABILITY_TOOL_NAMES = ("retrieval", "read_kb_document")
# Persisted marker from the original KB-only grants; adopted by requirement sync.
KB_CAPABILITY_CONFIG_KEY = "_managed_by_kb_capability"


async def sync_knowledge_base_capability_assignments(
    db: Any, *, agent_ids: Collection[str] | None = None, session: AsyncSession | None = None
) -> int:
    """Reconcile KB grants together with their shared skill and runtime requirements."""
    from framework.services.agent_tool_requirements import sync_agent_tool_requirements

    return await sync_agent_tool_requirements(db, agent_ids=agent_ids, session=session)
