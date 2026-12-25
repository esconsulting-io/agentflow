"""The lifecycle contract must preserve archives and refuse to discard conflicting state."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from agentflow_core.database.connection import get_database
from tests.fixtures.legacy_lifecycle import legacy_lifecycle_schema

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_lifecycle_drop_round_trip_preserves_archive_time_and_publication(processing_tenant):
    """Fails if rollback revives an archive, publishes a draft, or substitutes the migration time."""
    db = await get_database()
    archived = datetime(2025, 1, 2, tzinfo=UTC)
    async with db.engine.begin() as connection:
        await connection.execute(
            text("INSERT INTO conversations (id, origin_type, archived_at) VALUES ('past', 'user_chat', :stamp)"),
            {"stamp": archived},
        )
        await connection.execute(
            text("""
            INSERT INTO custom_api_integrations
                (slug, display_name, description, base_url, auth_type, created_by_user_id,
                 updated_by_user_id, archived_at)
            VALUES ('past', 'Archive', 'Archived', 'https://example.org', 'none', 'owner', 'owner', :stamp)
            """),
            {"stamp": archived},
        )
        await connection.execute(
            text("""
            INSERT INTO knowledge_bases (id, name, config, published_at, archived_at)
            VALUES (gen_random_uuid(), 'draft', '{}', NULL, NULL),
                   (gen_random_uuid(), 'published', '{}', :stamp, NULL),
                   (gen_random_uuid(), 'retired', '{}', :stamp, :stamp)
            """),
            {"stamp": archived},
        )

    async with legacy_lifecycle_schema(db), db.engine.connect() as connection:
        assert (await connection.execute(text("SELECT is_active FROM conversations WHERE id='past'"))).one() == (False,)
        assert (
            await connection.execute(
                text("SELECT is_active, deleted_at FROM custom_api_integrations WHERE slug='past'")
            )
        ).one() == (False, archived)
        assert (
            await connection.execute(
                text(
                    "SELECT name, is_active FROM knowledge_bases WHERE name IN ('draft','published','retired') "
                    "ORDER BY name"
                )
            )
        ).all() == [("draft", False), ("published", True), ("retired", False)]

    async with db.engine.connect() as connection:
        assert await connection.scalar(text("SELECT archived_at FROM conversations WHERE id='past'")) == archived
        assert (
            await connection.scalar(text("SELECT archived_at FROM custom_api_integrations WHERE slug='past'"))
            == archived
        )
        assert (
            await connection.execute(text("SELECT published_at, archived_at FROM knowledge_bases WHERE name='retired'"))
        ).one() == (archived, archived)
        assert await connection.scalar(text("SELECT to_regclass('idx_conversations_cursor')")) is None
        assert await connection.scalar(text("SELECT to_regclass('idx_conversations_live_cursor')")) is not None


async def test_lifecycle_drop_refuses_to_lose_an_old_writers_archive(processing_tenant):
    """Fails if the contract drops a legacy timestamp that differs from the canonical archive."""
    db = await get_database()
    with pytest.raises(RuntimeError, match="custom_api_integrations: reconcile legacy lifecycle state"):
        async with legacy_lifecycle_schema(db), db.engine.begin() as connection:
            await connection.execute(text("ALTER TABLE custom_api_integrations DISABLE TRIGGER USER"))
            await connection.execute(
                text("""
                INSERT INTO custom_api_integrations
                    (slug, display_name, description, base_url, auth_type, created_by_user_id, updated_by_user_id,
                     is_active, deleted_at, archived_at)
                VALUES ('conflict', 'Conflict', 'Conflict', 'https://example.org', 'none', 'owner', 'owner',
                        false, now(), '2025-01-02')
                """)
            )
            await connection.execute(text("ALTER TABLE custom_api_integrations ENABLE TRIGGER USER"))

    async with db.engine.connect() as connection:
        assert (
            await connection.scalar(
                text("SELECT deleted_at <> archived_at FROM custom_api_integrations WHERE slug='conflict'")
            )
            is True
        )
        assert await connection.scalar(text("SELECT to_regclass('idx_conversations_cursor')")) is not None
