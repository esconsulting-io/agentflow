"""Real PostgreSQL seek order, page-only enrichment, and live update semantics."""

from datetime import datetime, timedelta
import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import event, text, update
from sqlalchemy.exc import IntegrityError

from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_visibility import ConversationReadVisibility
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_pages import ConversationPageFilters, ConversationPagePosition
from agentflow_core.database.migration_models import Agent, Conversation, ConversationPart, ConversationRun

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("failure", ["partial", "invalid"])
async def test_concurrent_cursor_index_migration_recovers_interrupted_builds(
    processing_tenant, failure, _legacy_lifecycle_database
):
    migration = importlib.import_module("agentflow_core.migrations.versions.0268_conversation_cursor_indexes")
    db = await get_database()

    def apply(connection, *, downgrade=False, interrupt=False):
        context = MigrationContext.configure(connection)

        class InterruptedOperations(Operations):
            builds = 0

            def execute(self, statement, **kwargs):
                if str(statement).startswith("CREATE INDEX CONCURRENTLY"):
                    self.builds += 1
                    if self.builds == 3:
                        raise RuntimeError("Simulated interruption after two committed indexes")
                return super().execute(statement, **kwargs)

        original = migration.op
        migration.op = InterruptedOperations(context) if interrupt else Operations(context)
        try:
            with context.begin_transaction():
                migration.downgrade() if downgrade else migration.upgrade()
        finally:
            migration.op = original

    async with db.engine.connect() as connection:
        await connection.run_sync(lambda c: apply(c, downgrade=True))
    if failure == "partial":
        async with db.engine.connect() as connection:
            with pytest.raises(RuntimeError, match="Simulated interruption"):
                await connection.run_sync(lambda c: apply(c, interrupt=True))
        async with db.async_session_factory() as session:
            completed = await session.scalar(
                text(
                    "SELECT count(*) FROM pg_index WHERE indexrelid IN "
                    "(to_regclass('idx_conversations_cursor'), to_regclass('idx_conversations_partition_cursor')) "
                    "AND indisvalid"
                )
            )
            assert completed == 2
    else:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Conversation(id=str(uuid4()), origin_type="user_chat"),
                    Conversation(id=str(uuid4()), origin_type="user_chat"),
                ]
            )
            await session.commit()
        async with db.engine.connect() as connection:
            connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
            # A real failed concurrent build leaves the same invalid catalog
            # state as cancellation or a statement timeout during index creation.
            with pytest.raises(IntegrityError):
                await connection.execute(
                    text("CREATE UNIQUE INDEX CONCURRENTLY idx_conversations_cursor ON conversations ((1))")
                )
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass('idx_conversations_cursor')")
                )
                is False
            )

    async with db.engine.connect() as connection:
        await connection.run_sync(apply)
    retry_statements = []

    def capture_retry(_conn, _cursor, statement, *_args):
        retry_statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", capture_retry)
    try:
        async with db.engine.connect() as connection:
            await connection.run_sync(apply)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", capture_retry)
    # Rechecking a completed migration must not rebuild working hot-table indexes.
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in retry_statements)
    async with db.async_session_factory() as session:
        for name, _ in migration._INDEXES:
            assert (
                await session.scalar(
                    text("SELECT indisvalid AND NOT indisunique FROM pg_index WHERE indexrelid = to_regclass(:name)"),
                    {"name": name},
                )
                is True
            )


async def test_seek_pages_bound_summaries_and_resolve_latest_run_ties(processing_tenant):
    db = await get_database()
    agent_id = str(uuid4())
    prefix = uuid4().hex
    ids = [f"{prefix}-{n:02}" for n in range(8)]
    timestamp = datetime(2026, 1, 1, 12)
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=prefix, is_system_agent=False))
        await session.flush()
        session.add_all(
            Conversation(
                id=id,
                origin_type="user_chat",
                title="Café 50%_off" if n in (1, 3) else "Café 50XXoff",
                agent_id=agent_id,
                scope_partition_key=f"account-{n % 3}",
                created_at=timestamp,
                updated_at=timestamp,
            )
            for n, id in enumerate(ids)
        )
        await session.flush()
        session.add_all(
            [
                ConversationRun(
                    id=prefix + "-old-active",
                    conversation_id=ids[7],
                    status="running",
                    started_at=timestamp - timedelta(seconds=1),
                ),
                ConversationRun(id=prefix + "-a", conversation_id=ids[7], status="failed", started_at=timestamp),
                ConversationRun(id=prefix + "-z", conversation_id=ids[7], status="completed", started_at=timestamp),
            ]
        )
        feedback = [
            (ids[7], "thumbs_up", {}),
            (ids[7], "thumbs_down", {}),
            (ids[5], "thumbs_up", {}),
            (ids[4], "thumbs_down", {}),
            *[
                (ids[6], "thumbs_down", {"extra_metadata": {flag: True}})
                for flag in ("hidden", "ui_hidden", "injected")
            ],
            (ids[6], "thumbs_down", {"parent_call_id": "child"}),
            (ids[6], "thumbs_down", {"replaced_at": timestamp}),
            (ids[6], "thumbs_down", {"status": "pending_reflection"}),
        ]
        session.add_all(
            ConversationPart(
                id=f"{prefix}-part-{n}", conversation_id=id, seq=n, part_type="agent_text", feedback=rating, **extra
            )
            for n, (id, rating, extra) in enumerate(feedback)
        )
        await session.commit()

    filters = ConversationPageFilters(agent_id=agent_id)
    visibility = ConversationReadVisibility(processing_tenant, None)
    statements, summary_ids = [], []

    def capture(_conn, _cursor, sql, _parameters, context, _many):
        statements.append(sql)
        if "ORDER BY conversation_runs.started_at DESC" in sql:
            summary_ids.append(
                {value for key, value in context.compiled_parameters[0].items() if key.startswith("id_")}
            )

    event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        first = await ConversationService.list_conversation_page(filters=filters, visibility=visibility, limit=2)
        assert [c.id for c in first.conversations] == ids[:5:-1]
        assert first.has_more is True
        assert first.conversations[0].latest_run_status == "completed"
        assert first.conversations[0].has_active_generation is True
        assert (first.conversations[0].has_positive_feedback, first.conversations[0].has_negative_feedback) == (
            True,
            True,
        )
        assert first.conversations[1].latest_run_status is None
        assert (first.conversations[1].has_positive_feedback, first.conversations[1].has_negative_feedback) == (
            False,
            False,
        )
        assert summary_ids == [set(ids[:5:-1])]
        assert len(statements) == 3
        statements.clear()
        summary_ids.clear()
        single = await ConversationService.list_conversation_page(filters=filters, visibility=visibility, limit=1)
        assert len(statements) == 3
        assert summary_ids == [{single.conversations[0].id}]
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        assert not any("count(" in sql.lower() for sql in statements)
        statements.clear()
        matching = await ConversationService.list_conversation_page(
            filters=ConversationPageFilters(agent_id=agent_id, title_query="CAFé 50%_"),
            visibility=visibility,
            limit=1,
        )
        assert [c.id for c in matching.conversations] == [ids[3]]
        assert matching.has_more
        assert len(statements) == 3
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", capture)

    for keys in [None, ("account-0",), ("account-0", "account-1"), ()]:
        visibility = ConversationReadVisibility(processing_tenant, keys)
        seen, after = [], None
        while True:
            page = await ConversationService.list_conversation_page(
                filters=filters, limit=2, after=after, visibility=visibility
            )
            seen.extend(c.id for c in page.conversations)
            for item in page.conversations:
                if item.id in ids[4:6]:
                    assert (item.has_positive_feedback, item.has_negative_feedback) == (
                        item.id == ids[5],
                        item.id == ids[4],
                    )
            if not page.has_more:
                break
            last = page.conversations[-1]
            after = ConversationPagePosition(last.updated_at, last.id)
        expected = [id for n, id in reversed(list(enumerate(ids))) if keys is None or f"account-{n % 3}" in keys]
        assert seen == expected
        assert len(seen) == len(set(seen))

    # A new tie sorts before the saved cursor; an edited old row moves ahead of
    # it. Neither appears in continuation, and both appear after a fresh load.
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=prefix + "-99",
                origin_type="user_chat",
                title="Inserted tie",
                agent_id=agent_id,
                created_at=timestamp,
                updated_at=timestamp,
            )
        )
        await session.execute(
            update(Conversation).where(Conversation.id == ids[0]).values(updated_at=timestamp + timedelta(seconds=1))
        )
        await session.commit()
    continuation = await ConversationService.list_conversation_page(
        filters=filters,
        limit=100,
        visibility=ConversationReadVisibility(processing_tenant, None),
        after=ConversationPagePosition(timestamp, ids[6]),
    )
    assert [c.id for c in continuation.conversations] == ids[5:0:-1]
    refreshed = await ConversationService.list_conversation_page(filters=filters, limit=2)
    assert [c.id for c in refreshed.conversations] == [ids[0], prefix + "-99"]
    detail = await ConversationService.get_conversation(ids[7])
    assert detail.latest_run_status == "completed"
