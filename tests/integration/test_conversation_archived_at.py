"""conversations.archived_at is the conversation's lifecycle column; is_active follows it for the previous release."""

from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import text

from agentflow_core._migration_imports import migration_imports
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_read_store import ConversationReadStore

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = "auth0|archived-at-owner"


async def _flags(conversation_id: str) -> tuple[bool, bool]:
    """(archived_at IS NULL, is_active) for one conversation."""
    db = await get_database()
    async with db.async_session_factory() as session:
        row = (
            await session.execute(
                text("SELECT archived_at IS NULL, is_active FROM conversations WHERE id = :id"), {"id": conversation_id}
            )
        ).one()
        return row[0], row[1]


async def _archived_at(conversation_id: str):
    db = await get_database()
    async with db.async_session_factory() as session:
        return await session.scalar(
            text("SELECT archived_at FROM conversations WHERE id = :id"), {"id": conversation_id}
        )


async def _listed_ids() -> set[str]:
    db = await get_database()
    return {
        conversation.id
        for conversation in await ConversationReadStore(db).list_conversations(user_id=_OWNER, limit=200)
    }


async def test_archived_conversation_is_hidden_and_restorable(
    _legacy_lifecycle_database, processing_tenant: str
) -> None:
    """Fails when archiving no longer hides a conversation from the list, unarchiving does not bring it back, a second
    archive moves the first archive time, or the legacy is_active flag stops following archived_at (ES-1021)."""
    conversation = await ConversationService.create_conversation(owner_user_id=_OWNER, title="Archive me")
    conversation_id = conversation.id
    assert conversation.is_active is True
    assert await _flags(conversation_id) == (True, True)
    assert conversation_id in await _listed_ids()

    archived = await ConversationService.update_conversation(conversation_id, archived=True)
    assert archived is not None and archived.is_active is False and archived.archived_at is not None
    assert await _flags(conversation_id) == (False, False)
    assert conversation_id not in await _listed_ids()

    first_archive = await _archived_at(conversation_id)
    await ConversationService.update_conversation(conversation_id, archived=True)
    assert await _archived_at(conversation_id) == first_archive

    restored = await ConversationService.update_conversation(conversation_id, archived=False)
    assert restored is not None and restored.is_active is True and restored.archived_at is None
    assert await _flags(conversation_id) == (True, True)
    assert conversation_id in await _listed_ids()

    # The previous release (rolling deploy) archives and restores through is_active; archived_at follows.
    db = await get_database()
    for is_active, expected in ((False, (False, False)), (True, (True, True))):
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE conversations SET is_active = :flag WHERE id = :id"),
                {"flag": is_active, "id": conversation_id},
            )
            await session.commit()
        assert await _flags(conversation_id) == expected

    # A previous-release insert of an archived row lands archived.
    legacy_id = f"conv_{uuid4().hex[:12]}"
    async with db.async_session_factory() as session:
        await session.execute(
            text("INSERT INTO conversations (id, origin_type, is_active) VALUES (:id, 'user_chat', false)"),
            {"id": legacy_id},
        )
        await session.commit()
    assert await _flags(legacy_id) == (False, False)

    # An update that sets neither column leaves both alone.
    async with db.async_session_factory() as session:
        await session.execute(text("UPDATE conversations SET title = 'Renamed' WHERE id = :id"), {"id": legacy_id})
        await session.commit()
    assert await _flags(legacy_id) == (False, False)


async def test_migration_backfills_archived_at_from_the_flag(
    _legacy_lifecycle_database, processing_tenant: str
) -> None:
    """Fails when the expand migrations lose an archived conversation or archive a live one on upgrade, or the
    downgrade does not leave is_active as the record of which conversations are archived (ES-1021)."""
    with migration_imports():
        migrations = [
            importlib.import_module("agentflow_core.migrations.versions.0502_conversation_archived_at"),
            importlib.import_module("agentflow_core.migrations.versions.0503_conversation_archived_at_fill"),
        ]
    db = await get_database()
    live_id, archived_id = f"conv_{uuid4().hex[:12]}", f"conv_{uuid4().hex[:12]}"

    def apply(connection, *, downgrade: bool = False) -> None:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            for migration in reversed(migrations) if downgrade else migrations:
                with context.begin_transaction():
                    migration.downgrade() if downgrade else migration.upgrade()

    async with db.engine.connect() as connection:
        await connection.run_sync(lambda c: apply(c, downgrade=True))
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO conversations (id, origin_type, is_active) "
                    "VALUES (:live, 'user_chat', true), (:archived, 'user_chat', false)"
                ),
                {"live": live_id, "archived": archived_id},
            )
            await session.commit()
    finally:
        async with db.engine.connect() as connection:
            await connection.run_sync(lambda c: apply(c))

    assert await _flags(live_id) == (True, True)
    assert await _flags(archived_id) == (False, False)
    async with db.async_session_factory() as session:
        backfilled = (
            await session.execute(
                text("SELECT archived_at = updated_at FROM conversations WHERE id = :id"), {"id": archived_id}
            )
        ).scalar_one()
        indexes = set(
            (
                await session.execute(
                    text(
                        "SELECT indexrelid::regclass::text FROM pg_index "
                        "WHERE indrelid = 'conversations'::regclass AND indisvalid"
                    )
                )
            ).scalars()
        )
    assert backfilled is True
    assert {
        "idx_conversations_live_cursor",
        "idx_conversations_live_partition_cursor",
        "conversation_topic_live_eligible_idx",
        "idx_conversations_cursor",
        "idx_conversations_partition_cursor",
        "conversation_topic_eligible_idx",
    } <= indexes
    assert "idx_conversations_is_active" not in indexes
