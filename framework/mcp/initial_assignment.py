"""Initial MCP server import: converge an explicit assignment's first eligible tool set.

``McpService`` calls these under its own server, agent and tool locks; they hold no service state, so they live
apart from ``framework.mcp.server_assignment`` (which builds on ``McpService``).
"""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def pending_initial_server_agents(session: AsyncSession, *, server_id: str) -> list[str]:
    """Read pending agents under the caller's server row lock, before advisory locks."""
    return list(
        (
            await session.execute(
                text(
                    "SELECT agent_id FROM agent_mcp_servers WHERE server_id=CAST(:server AS uuid) "
                    "AND archived_at IS NULL AND initial_import_pending ORDER BY agent_id"
                ),
                {"server": server_id},
            )
        )
        .scalars()
        .all()
    )


async def complete_initial_server_assignments(
    session: AsyncSession, *, server_id: str, agent_ids: Collection[str], tool_names: Collection[str]
) -> None:
    """Converge the first eligible tool set under the caller's server, agent and tool locks."""
    if not agent_ids:
        return
    tools = (
        await session.execute(
            text(
                "SELECT id,name FROM tools WHERE source='mcp_server' AND available AND archived_at IS NULL "
                "AND configuration->'mcp'->>'server_id'=:server "
                "AND configuration->'mcp'->>'catalog_status'='active' "
                "AND name=ANY(CAST(:names AS text[])) ORDER BY name"
            ),
            {"server": server_id, "names": list(tool_names)},
        )
    ).all()
    if tools:
        await session.execute(
            text("""
            INSERT INTO agent_tools(agent_id,tool_id,config,is_active,assignment_source)
            SELECT assignment.agent_id,tool.id,'{}'::jsonb,true,'user'
            FROM agent_mcp_servers assignment CROSS JOIN tools tool
            WHERE assignment.server_id=CAST(:server AS uuid) AND assignment.archived_at IS NULL
              AND assignment.initial_import_pending AND assignment.agent_id=ANY(CAST(:agents AS text[]))
              AND tool.id=ANY(CAST(:tools AS uuid[])) AND tool.available AND tool.archived_at IS NULL
            ON CONFLICT(agent_id,tool_id) DO NOTHING
        """),
            {"server": server_id, "agents": list(agent_ids), "tools": [str(tool.id) for tool in tools]},
        )
    await session.execute(
        text(
            "UPDATE agent_mcp_servers SET initial_import_pending=false,updated_at=now() "
            "WHERE server_id=CAST(:server AS uuid) AND agent_id=ANY(CAST(:agents AS text[]))"
        ),
        {"server": server_id, "agents": list(agent_ids)},
    )
    # Explicit server assignment already converges the readers required by every MCP tool.
