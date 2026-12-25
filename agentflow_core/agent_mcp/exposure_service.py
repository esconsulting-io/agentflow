"""Persistence for per-agent MCP server exposure (tenant ``agent_mcp_exposures`` table).

``public_id`` is minted when an exposure is first created and kept by every later update, so a connected client's
URL keeps working while the exposure is reconfigured. Deleting the exposure (which cascades to its grants) and
creating it again yields a new URL.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import text as sa_text

from agentflow_core.agent_mcp.contract import AGENT_MCP_TOOL_NAMES, SERVER_NAME_RE, AgentMcpToolName, new_public_id
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class AgentMcpExposure:
    agent_id: str
    public_id: str
    enabled: bool
    enabled_tools: tuple[AgentMcpToolName, ...]
    server_name: str
    instructions: str | None
    created_by_user_id: str
    updated_by_user_id: str
    created_at: datetime
    updated_at: datetime


def validate_enabled_tools(value: Sequence[str]) -> tuple[AgentMcpToolName, ...]:
    """Exact tool-name contract: known names only, no duplicates, stored in canonical order."""
    unknown = sorted(set(value) - set(AGENT_MCP_TOOL_NAMES))
    if unknown:
        raise ValueError(f"Unknown MCP tool name(s): {', '.join(unknown)}")
    if len(set(value)) != len(value):
        raise ValueError("enabled_tools must not contain duplicates")
    return tuple(name for name in AGENT_MCP_TOOL_NAMES if name in value)


def validate_server_name(value: str) -> str:
    if not SERVER_NAME_RE.match(value):
        raise ValueError(
            "server_name must be 1-64 lowercase letters, digits, '-' or '_' and start with a letter or digit"
        )
    return value


def _row_to_exposure(row: Any) -> AgentMcpExposure:
    """Build an exposure from a row holding every ``agent_mcp_exposures`` column under its own name."""
    mapping = row._mapping
    return AgentMcpExposure(
        agent_id=mapping["agent_id"],
        public_id=mapping["public_id"],
        enabled=mapping["enabled"],
        enabled_tools=validate_enabled_tools(list(mapping["enabled_tools"])),
        server_name=mapping["server_name"],
        instructions=mapping["instructions"],
        created_by_user_id=mapping["created_by_user_id"],
        updated_by_user_id=mapping["updated_by_user_id"],
        created_at=mapping["created_at"],
        updated_at=mapping["updated_at"],
    )


@dataclass(frozen=True, slots=True)
class AgentMcpExposureView:
    """An agent resolved by id or name, with its exposure (``None`` when never configured)."""

    agent_id: str
    agent_name: str
    exposure: AgentMcpExposure | None


async def load_agent_mcp_exposure_view(
    agent_ref: str, *, session: AsyncSession | None = None
) -> AgentMcpExposureView | None:
    """Resolve ``agent_ref`` (DB id or case-insensitive name) and its exposure in one query and one checkout."""
    async with tenant_session_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(
                "SELECT a.id AS resolved_agent_id, a.name AS resolved_agent_name, e.* "
                "FROM agents a LEFT JOIN agent_mcp_exposures e ON e.agent_id = a.id "
                "WHERE a.id = :agent_ref OR lower(a.name) = lower(:agent_ref) "
                "LIMIT 1"
            ),
            {"agent_ref": agent_ref},
        )
        row = result.first()
    if row is None:
        return None
    mapping = row._mapping
    return AgentMcpExposureView(
        agent_id=str(mapping["resolved_agent_id"]),
        agent_name=mapping["resolved_agent_name"],
        exposure=_row_to_exposure(row) if mapping["agent_id"] is not None else None,
    )


async def upsert_agent_mcp_exposure(
    *,
    agent_id: str,
    enabled: bool,
    enabled_tools: tuple[AgentMcpToolName, ...],
    server_name: str,
    instructions: str | None,
    user_id: str,
    session: AsyncSession | None = None,
) -> AgentMcpExposure:
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            sa_text(
                "INSERT INTO agent_mcp_exposures "
                "(agent_id, public_id, enabled, enabled_tools, server_name, instructions, created_by_user_id, "
                "updated_by_user_id) "
                "VALUES (:agent_id, :public_id, :enabled, CAST(:enabled_tools AS jsonb), :server_name, :instructions, "
                ":user_id, :user_id) "
                # public_id is deliberately absent from the update list: reconfiguring keeps the URL.
                "ON CONFLICT (agent_id) DO UPDATE SET enabled = EXCLUDED.enabled, "
                "enabled_tools = EXCLUDED.enabled_tools, server_name = EXCLUDED.server_name, "
                "instructions = EXCLUDED.instructions, updated_by_user_id = EXCLUDED.updated_by_user_id, "
                "updated_at = now() "
                "RETURNING *"
            ),
            {
                "agent_id": agent_id,
                "public_id": new_public_id(),
                "enabled": enabled,
                "enabled_tools": json.dumps(list(enabled_tools)),
                "server_name": server_name,
                "instructions": instructions,
                "user_id": user_id,
            },
        )
        row = result.one()
    return _row_to_exposure(row)


async def delete_agent_mcp_exposure(agent_id: str, *, session: AsyncSession | None = None) -> bool:
    async with tenant_write_scope(session) as scoped:
        result = await scoped.execute(
            sa_text("DELETE FROM agent_mcp_exposures WHERE agent_id = :agent_id RETURNING agent_id"),
            {"agent_id": agent_id},
        )
        deleted = result.first() is not None
    return deleted
