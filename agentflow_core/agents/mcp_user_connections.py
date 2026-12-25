"""Read-only, secret-free member connection listing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import sqlalchemy as sa

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.mcp_assignment import _EFFECTIVE_SERVER_ASSIGNMENT
from agentflow_core.identity.principal import AuthenticatedPrincipal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class McpUserConnection:
    server_id: str
    server_name: str
    display_name: str
    credential_id: str | None
    status: Literal["active", "disabled", "needs_reauth", "not_connected", "connecting"]


async def list_user_connections(
    principal: AuthenticatedPrincipal, *, session: AsyncSession | None = None
) -> list[McpUserConnection]:
    """One query regardless of the number of servers, credentials or assigned tools."""
    AgentFactory.ensure_implementations_registered()
    excluded_agents = [name for name in AgentFactory.list_implementations() if not agent_is_accessible(name, principal)]
    async with tenant_session_scope(session) as scoped:
        rows = await scoped.execute(
            sa.text(f"""
                SELECT s.id::text AS server_id, s.name AS server_name, s.display_name,
                       credential.id::text AS credential_id,
                       CASE WHEN NOT s.available THEN 'disabled'
                            WHEN credential.id IS NULL THEN 'not_connected'
                            WHEN credential.status = 'pending_projection' THEN 'connecting'
                            WHEN credential.status = 'active' AND NOT credential.refreshable
                                 AND credential.token_expires_at <= now()
                            THEN 'needs_reauth' ELSE credential.status END AS status
                FROM mcp_servers AS s
                LEFT JOIN mcp_credentials AS credential
                  ON credential.server_id = s.id AND credential.credential_scope = 'user'
                 AND credential.user_id = :user_id
                WHERE s.auth_type = 'oauth'
                  AND (credential.id IS NOT NULL OR (s.available AND EXISTS (
                    SELECT 1 FROM agents a WHERE a.available AND a.archived_at IS NULL
                    AND a.name <> ALL(CAST(:excluded_agents AS text[]))
                    AND ({_EFFECTIVE_SERVER_ASSIGNMENT})
                  )))
                ORDER BY s.display_name, s.id
            """),  # noqa: S608  # QRY-5[module-constant]: `_EFFECTIVE_SERVER_ASSIGNMENT` is a module-level CTE
            {"user_id": principal.user_id, "excluded_agents": excluded_agents},
        )
        return [McpUserConnection(**dict(row._mapping)) for row in rows]


async def member_can_connect_server(
    server_id: str, principal: AuthenticatedPrincipal, *, session: AsyncSession | None = None
) -> bool:
    """One assignment read; admin-only agents never authorize ordinary member OAuth."""
    async with tenant_session_scope(session) as scoped:
        names = (
            (
                await scoped.execute(
                    sa.text(f"""
            SELECT a.name FROM agents a JOIN mcp_servers s ON s.id = CAST(:server_id AS uuid)
            WHERE a.available AND a.archived_at IS NULL AND s.available AND ({_EFFECTIVE_SERVER_ASSIGNMENT})
        """),  # noqa: S608  # QRY-5[module-constant]: `_EFFECTIVE_SERVER_ASSIGNMENT` is a module-level CTE
                    {"server_id": server_id},
                )
            )
            .scalars()
            .all()
        )
    return any(agent_is_accessible(name, principal) for name in names)
