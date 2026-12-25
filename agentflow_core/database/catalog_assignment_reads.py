"""Catalog definition row locks and assignment reads used by the tool and artifact type endpoints.

Each function runs inside the caller's session, so the endpoint keeps its transactions and lock order.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.utils.json_types import JsonObject


async def lock_artifact_type_row(session: AsyncSession, artifact_type_id: str) -> None:
    """Lock one artifact type row ``FOR UPDATE`` for the rest of the caller's transaction."""
    await session.execute(
        text("SELECT id FROM artifacts WHERE id=CAST(:id AS uuid) FOR UPDATE"), {"id": artifact_type_id}
    )


async def active_agent_creators(session: AsyncSession, agent_ids: list[str]) -> dict[str, str | None]:
    """``{agent id: created_by_user_id}`` for the active agents among ``agent_ids``; code-defined agents map to None."""
    rows = await session.execute(
        text("SELECT id, created_by_user_id FROM agents WHERE id = ANY(CAST(:ids AS text[])) AND archived_at IS NULL"),
        {"ids": agent_ids},
    )
    return {row.id: row.created_by_user_id for row in rows}


async def agent_tool_assignment_configs(
    session: AsyncSession, agent_id: str, tool_id: str | None
) -> dict[str, JsonObject | None]:
    """``{tool id: config}`` of the agent's active tool assignments (only ``tool_id`` when it is given)."""
    return {
        str(row.tool_id): row.config
        for row in await session.execute(
            text("""
                    SELECT at.tool_id, at.config FROM agent_tools at
                    WHERE at.agent_id = :agent_id AND at.archived_at IS NULL
                      AND (CAST(:tool_id AS uuid) IS NULL OR at.tool_id = CAST(:tool_id AS uuid))
                """),
            {"agent_id": agent_id, "tool_id": tool_id},
        )
    }
