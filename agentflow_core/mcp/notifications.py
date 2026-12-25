"""Expire a server catalog when its transport sends a change notification."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from typing import cast
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.connection import get_database
from agentflow_core.database.mcp_tool_access import UNSETTLED_MARKER_STEP
from agentflow_core.mcp_contract import (
    validate_uuid_string,
)
from agentflow_core.utils.datetime_utils import utc_now_aware


@asynccontextmanager
async def _mcp_session(session: AsyncSession | None, *, write: bool = False) -> AsyncIterator[AsyncSession]:
    """Own only sessions opened here; caller transactions retain their commit boundary."""
    if session is not None:
        yield session
        return
    async with (await get_database()).async_session_factory() as owned:
        yield cast(AsyncSession, owned)
        if write:
            await owned.commit()


class McpServiceError(RuntimeError):
    """Raised for MCP management contract violations."""


def _require_uuid(value: str, *, field_name: str) -> str:
    try:
        return validate_uuid_string(value, field_name=field_name)
    except ValueError as exc:
        raise McpServiceError(str(exc)) from exc


async def invalidate_notified_catalog(
    *, server_id: str, credential_id: str, endpoint: str, session: AsyncSession | None = None
) -> None:
    """Expire only the catalog authority bound to the notifying transport; never import or assign."""
    async with _mcp_session(session, write=True) as scoped:
        server = await scoped.execute(
            sa.text("SELECT auth_type FROM mcp_servers WHERE id = :id AND endpoint_url = :endpoint FOR UPDATE"),
            {"id": _require_uuid(server_id, field_name="server_id"), "endpoint": endpoint},
        )
        auth_type = server.scalar_one_or_none()
        if auth_type is None:
            return
        if auth_type == "oauth":
            # ``updated_at`` stays: it fences refreshes against changes of the credential itself and older refreshes.
            # A list that is already unsettled keeps its limit; every other list is suspended now.
            await scoped.execute(
                sa.text("""
                    UPDATE mcp_credentials SET
                        tool_projection_refreshed_at = CASE
                            WHEN tool_projection_refresh_after < tool_projection_refreshed_at
                            THEN tool_projection_refreshed_at END,
                        tool_projection_refresh_after = CASE
                            WHEN tool_projection_refresh_after < tool_projection_refreshed_at
                            THEN tool_projection_refresh_after - CAST(:marker_step AS interval)
                            ELSE CAST(:notified_at AS timestamptz) END
                    WHERE id = :credential_id AND server_id = :server_id
                      AND auth_type = 'oauth' AND credential_scope = 'user'
                """),
                {
                    "credential_id": _require_uuid(credential_id, field_name="credential_id"),
                    "server_id": server_id,
                    "notified_at": utc_now_aware(),
                    "marker_step": UNSETTLED_MARKER_STEP,
                },
            )
        else:
            await scoped.execute(
                sa.text("""
                    UPDATE mcp_servers SET last_catalog =
                        COALESCE(last_catalog, '{}'::jsonb) || CAST(:notification AS jsonb)
                    WHERE id = :server_id
                """),
                {"server_id": server_id, "notification": json.dumps({"notification_token": str(uuid.uuid4())})},
            )
