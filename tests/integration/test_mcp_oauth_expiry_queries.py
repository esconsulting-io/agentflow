"""Real PostgreSQL proof for expiry summary and worker candidate predicates.

Uses a connection-local temporary table only; DATABASE_URL is the standard CI
database. No application rows are read or changed by this test.
"""

from datetime import timedelta
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from agentflow_core.mcp.service import McpService
from agentflow_core.utils.datetime_utils import utc_now_aware

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_expired_nonrefreshable_summary_and_worker_candidates_are_consistent():
    database_url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+asyncpg")
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as connection, connection.begin():
            await connection.execute(
                sa.text("""
                    CREATE TEMPORARY TABLE mcp_credentials (
                        id uuid PRIMARY KEY, server_id uuid NOT NULL,
                        credential_scope text NOT NULL DEFAULT 'user', user_id text NOT NULL,
                        auth_type text NOT NULL DEFAULT 'oauth', status text NOT NULL DEFAULT 'active',
                        background_safe bool NOT NULL DEFAULT false, refreshable bool NOT NULL,
                        token_expires_at timestamptz, created_at timestamptz NOT NULL DEFAULT now(),
                        encrypted_payload jsonb DEFAULT '{"ciphertext":"isolated-query-fixture"}'::jsonb,
                        oauth_grant_id uuid, tool_projection_refresh_after timestamptz
                    ) ON COMMIT DROP
                """)
            )
            now = utc_now_aware()
            server_id = str(uuid.uuid4())
            fixtures = [
                ("expired", False, now - timedelta(seconds=1)),
                ("valid", False, now + timedelta(seconds=30)),
                ("refreshable", True, now - timedelta(seconds=1)),
                ("no_expiry", False, None),
            ]
            for user_id, refreshable, expiry in fixtures:
                await connection.execute(
                    sa.text("""
                        INSERT INTO mcp_credentials (id, server_id, user_id, refreshable, token_expires_at)
                        VALUES (:id, :server, :user, :refreshable, :expiry)
                    """),
                    {
                        "id": str(uuid.uuid4()),
                        "server": server_id,
                        "user": user_id,
                        "refreshable": refreshable,
                        "expiry": expiry,
                    },
                )
            async with AsyncSession(bind=connection) as session:
                for user_id, expected in [
                    ("expired", "needs_reauth"),
                    ("valid", "active"),
                    ("refreshable", "active"),
                    ("no_expiry", "active"),
                ]:
                    summaries = await McpService.list_visible_credential_summaries_by_server(
                        server_ids=[server_id], user_id=user_id, session=session
                    )
                    assert [(row.user_id, row.status) for row in summaries[server_id]] == [(user_id, expected)]
                due = await McpService.list_oauth_credentials_due_for_refresh(within_seconds=60, session=session)
                assert {row.user_id for row in due} == {"expired", "refreshable"}
                rows = await session.execute(sa.text("SELECT DISTINCT status FROM mcp_credentials"))
                assert rows.scalars().all() == ["active"]  # GET-style summaries never mutate stored status.
    finally:
        await engine.dispose()
