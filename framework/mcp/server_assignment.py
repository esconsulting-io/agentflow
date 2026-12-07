"""Explicit MCP server assignments and the effective access shared by resources and the directory."""

from __future__ import annotations

from collections.abc import Collection

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_database
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService, McpServiceError, _row_to_server
from framework.services.agent_tool_requirements import sync_agent_tool_requirements
from framework.services.execution_locks import acquire_locks, agent_lock_key, tool_lock_key
from framework.utils.db_session import session_scope

# An explicit assignment or an existing direct MCP tool assignment grants server reachability.
# Credentials and scoped-runtime enablement remain independent checks on every resource operation.
_EFFECTIVE_SERVER_ASSIGNMENT = """
    EXISTS (SELECT 1 FROM agent_mcp_servers assignment
        WHERE assignment.agent_id = a.id AND assignment.server_id = s.id AND assignment.is_active)
    OR EXISTS (SELECT 1 FROM agent_tools assignment JOIN tools tool ON tool.id = assignment.tool_id
        WHERE assignment.agent_id = a.id AND assignment.is_active AND tool.source = 'mcp_server'
          AND tool.available AND tool.archived_at IS NULL
          AND tool.configuration->'mcp'->>'server_id' = s.id::text)
"""


async def load_assigned_mcp_server(
    agent_id: str,
    *,
    server_id: str | None = None,
    server_name: str | None = None,
    session: AsyncSession | None = None,
) -> McpServerRecord | None:
    """Resolve one assigned, available server with one read; never initialize or mutate on a read path."""
    if (server_id is None) == (server_name is None):
        raise ValueError("Specify exactly one of server_id or server_name")
    predicate = "s.id = CAST(:server AS uuid)" if server_id is not None else "s.name = :server"
    async with session_scope(await get_database(), session) as scoped:
        row = (
            await scoped.execute(
                text(
                    f"SELECT s.* FROM mcp_servers s JOIN agents a ON a.id = :agent_id "  # noqa: S608  # QRY-5: `predicate` is an id-or-name literal (value binds as :server); `_EFFECTIVE_SERVER_ASSIGNMENT` is a module CTE
                    f"WHERE a.is_active AND a.available AND s.available AND {predicate} "
                    f"AND ({_EFFECTIVE_SERVER_ASSIGNMENT})"
                ),
                {"agent_id": agent_id, "server": server_id if server_id is not None else server_name},
            )
        ).first()
    return _row_to_server(row) if row is not None else None


async def list_assigned_mcp_server_ids(
    agent_ids: Collection[str],
    *,
    session: AsyncSession | None = None,
) -> dict[str, set[str]]:
    """Resolve an exact set of agents' server reachability in one query, independent of tool cardinality."""
    if not agent_ids:
        return {}
    async with session_scope(await get_database(), session) as scoped:
        rows = (
            await scoped.execute(
                text(
                    f"SELECT a.id AS agent_id, s.id::text AS server_id FROM agents a CROSS JOIN mcp_servers s "  # noqa: S608  # QRY-5: `_EFFECTIVE_SERVER_ASSIGNMENT` is a module-level CTE
                    f"WHERE a.id = ANY(CAST(:agent_ids AS text[])) AND a.is_active AND a.available AND s.available "
                    f"AND ({_EFFECTIVE_SERVER_ASSIGNMENT})"
                ),
                {"agent_ids": sorted(set(agent_ids))},
            )
        ).all()
    assigned = {agent_id: set() for agent_id in agent_ids}
    for row in rows:
        assigned[row.agent_id].add(row.server_id)
    return assigned


async def require_agent_mcp_manager(
    agent_id: str,
    *,
    actor_user_id: str,
    is_admin: bool,
    session: AsyncSession,
) -> None:
    agent = (
        await session.execute(
            text("SELECT created_by_user_id FROM agents WHERE id = :id AND is_active"), {"id": agent_id}
        )
    ).first()
    if agent is None:
        raise McpServiceError("Agent was not found")
    if not is_admin and agent.created_by_user_id != actor_user_id:
        raise PermissionError("Only the agent owner or a tenant admin may add integrations")


async def assign_integration_to_agent(
    *,
    agent_id: str,
    actor_user_id: str,
    is_admin: bool,
    server_id: str | None = None,
    tool_names: Collection[str] | None = None,
    session: AsyncSession | None = None,
) -> list[str]:
    """Add an exact integration selection, preserving existing tool and assignment overrides."""
    if (server_id is None) == (tool_names is None):
        raise ValueError("Specify exactly one integration source")
    owns_session = session is None
    db = await get_database()
    async with session_scope(db, session) as write_session:
        if server_id is not None:
            server = await McpService.get_server(server_id, session=write_session, for_update=True)
            if server is None or not server.available:
                raise McpServiceError("MCP server was not found or is unavailable")
            tools = (
                await write_session.execute(
                    text("""
                SELECT id, name FROM tools WHERE source = 'mcp_server' AND available AND archived_at IS NULL
                  AND configuration->'mcp'->>'server_id' = :server_id
                  AND configuration->'mcp'->>'catalog_status' = 'active' ORDER BY name
            """),
                    {"server_id": server_id},
                )
            ).all()
        else:
            assert tool_names is not None
            selected = sorted(set(tool_names))
            tools = (
                await write_session.execute(
                    text("""
                SELECT id, name FROM tools WHERE name=ANY(CAST(:names AS text[]))
                  AND source='system' AND available AND archived_at IS NULL ORDER BY name
            """),
                    {"names": selected},
                )
            ).all()
            if len(tools) != len(selected):
                raise McpServiceError("A required integration tool is unavailable")
        await acquire_locks(write_session, [agent_lock_key(agent_id), *(tool_lock_key(row.name) for row in tools)])
        await require_agent_mcp_manager(agent_id, actor_user_id=actor_user_id, is_admin=is_admin, session=write_session)
        if tools:
            current = (
                (
                    await write_session.execute(
                        text(
                            "SELECT id FROM tools WHERE id=ANY(CAST(:ids AS uuid[])) "
                            "AND available AND archived_at IS NULL"
                        ),
                        {"ids": [str(row.id) for row in tools]},
                    )
                )
                .scalars()
                .all()
            )
            if len(current) != len(tools):
                raise McpServiceError("An integration tool became unavailable while assigning it")
        if server_id is not None:
            await write_session.execute(
                text("""
                INSERT INTO agent_mcp_servers(agent_id,server_id,is_active,assigned_by_user_id,initial_import_pending)
                VALUES(:agent_id,CAST(:server_id AS uuid),true,:actor,:pending)
                ON CONFLICT(agent_id,server_id) DO UPDATE SET is_active=true,
                    assigned_by_user_id=EXCLUDED.assigned_by_user_id,
                    initial_import_pending=agent_mcp_servers.initial_import_pending OR EXCLUDED.initial_import_pending,
                    updated_at=now()
            """),
                {
                    "agent_id": agent_id,
                    "server_id": server_id,
                    "actor": actor_user_id,
                    "pending": server.last_catalog is None,
                },
            )
        if tools:
            await write_session.execute(
                text("""
                INSERT INTO agent_tools(agent_id,tool_id,config,is_active,assignment_source)
                SELECT :agent_id,id,'{}'::jsonb,true,'user' FROM tools WHERE id=ANY(CAST(:ids AS uuid[]))
                ON CONFLICT(agent_id,tool_id) DO NOTHING
            """),
                {"agent_id": agent_id, "ids": [str(row.id) for row in tools]},
            )
        await sync_agent_tool_requirements(db, agent_ids=[agent_id], session=write_session)
        if owns_session:
            await write_session.commit()
    return [row.name for row in tools]


async def pending_initial_server_agents(session: AsyncSession, *, server_id: str) -> list[str]:
    """Read pending agents under the caller's server row lock, before advisory locks."""
    return list(
        (
            await session.execute(
                text(
                    "SELECT agent_id FROM agent_mcp_servers WHERE server_id=CAST(:server AS uuid) "
                    "AND is_active AND initial_import_pending ORDER BY agent_id"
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
            WHERE assignment.server_id=CAST(:server AS uuid) AND assignment.is_active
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
