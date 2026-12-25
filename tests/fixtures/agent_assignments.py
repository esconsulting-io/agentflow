"""Agent configuration writes for tests, each in its own committed transaction.

Production callers join a caller-owned transaction through the ``*_in_session`` writers; these helpers open one for
tests that only need the write to land.
"""

from typing import Any

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.utils.db_session import write_scope


async def replace_agent_tools(db: PostgreSQLSessionPool, agent_id: str, tool_ids: list[str]) -> None:
    """Replace the agent's user-selected tools with exactly ``tool_ids``."""
    async with write_scope(db, None) as session:
        await AgentCatalogStore(db).replace_agent_assignments_in_session(session, agent_id, tool_ids=tool_ids)


async def update_agent_configuration(
    db: PostgreSQLSessionPool,
    agent_id: str,
    updates: dict[str, Any],
    *,
    tool_ids: list[str] | None = None,
    kb_ids: list[str] | None = None,
    skill_ids: list[str] | None = None,
    artifact_ids: list[str] | None = None,
    tool_approval_overrides: dict[str, bool] | None = None,
) -> AgentConfig | None:
    """Persist one agent configuration snapshot in a single transaction."""
    async with write_scope(db, None) as session:
        return await AgentCatalogStore(db).update_agent_configuration_in_session(
            session,
            agent_id,
            updates,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            tool_approval_overrides=tool_approval_overrides,
        )
