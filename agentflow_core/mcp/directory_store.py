"""Tenant-edited MCP server directory metadata, written for the integration directory endpoint."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession


async def set_mcp_directory_topic(session: AsyncSession, server_id: UUID, topic: str) -> RowMapping | None:
    """Lock the server row and set its directory topic.

    Returns ``catalog_id``, ``endpoint_url`` and ``previous_topic``, or None when the server does not exist. The caller
    owns the transaction.
    """
    return (
        (
            await session.execute(
                text(
                    "WITH previous AS (SELECT directory_topic FROM mcp_servers WHERE id=:id FOR UPDATE) "
                    "UPDATE mcp_servers SET directory_topic = :topic FROM previous WHERE id = :id "
                    "RETURNING catalog_id,endpoint_url,previous.directory_topic AS previous_topic"
                ),
                {"topic": topic, "id": server_id},
            )
        )
        .mappings()
        .one_or_none()
    )
