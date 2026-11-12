"""Migration 0245 re-keys in-flight execution rows to the id every lifecycle caller now derives."""

from __future__ import annotations

import importlib
import os
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.services.execution_contract import build_execution_part_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def test_upgrade_rekeys_pending_request_rows_to_the_derived_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the SQL digest drifts from ``build_execution_part_id`` (a background job, cancellation, or approval
    that started before the deploy could then never settle its row) or when settled rows are rewritten."""
    migration = importlib.import_module("migrations.versions.0275_conversation_scoped_execution_part_ids")
    engine = sa.create_engine(
        parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    )
    conversation_id = f"conv_migration_{uuid4().hex}"
    pending_call_id = f"call_pending_{uuid4().hex}"
    settled_call_id = f"call_settled_{uuid4().hex}"

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO conversations (id, origin_type, created_at, updated_at) "
                "VALUES (:id, 'user_chat', now(), now())"
            ),
            {"id": conversation_id},
        )
        connection.execute(
            sa.text(
                """
                INSERT INTO conversation_parts (id, conversation_id, part_type, seq, call_id, status, started_at)
                VALUES
                    (:pending, :conversation_id, 'tool_request', 1, :pending, 'queued', now()),
                    (:settled, :conversation_id, 'tool_request', 2, :settled, 'completed', now()),
                    (:settled || '__response', :conversation_id, 'tool_response', 3, :settled, 'completed', now())
                """
            ),
            {"pending": pending_call_id, "settled": settled_call_id, "conversation_id": conversation_id},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        rows = (
            connection.execute(
                sa.text("SELECT id FROM conversation_parts WHERE conversation_id = :id ORDER BY seq"),
                {"id": conversation_id},
            )
            .scalars()
            .all()
        )
        connection.execute(sa.text("DELETE FROM conversations WHERE id = :id"), {"id": conversation_id})
    engine.dispose()

    assert rows == [
        build_execution_part_id(conversation_id, pending_call_id),
        settled_call_id,
        f"{settled_call_id}__response",
    ]
