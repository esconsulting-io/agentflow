"""Atomic experiment deletion and catalog writes stay correct as selection size grows."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import outbox_service
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management import conversation_service
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database import connection, outbox_contract
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    Agent,
    AgentSubagents,
    AgentTools,
    Conversation,
    ConversationPart,
    ToolModel,
)
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings
from agentflow_core.utils.async_tasks import drain_background_tasks
from agentflow_core.workers import outbox_handlers  # noqa: F401 - registers HANDLER_CLEANUP_DELETED_CONVERSATIONS
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def cleanup_database(processing_tenant, monkeypatch):
    original = await get_database()
    config = original.config.model_copy(update={"pool_size": 1, "max_overflow": 0})
    registry = TenantDatabaseRegistry(
        create_database=lambda _tenant: PostgreSQLSessionPool(config),
        max_instances=1,
        settings=TenantDatabaseRegistrySettings(enabled=True, tenant_admission_limit=1, admission_timeout_seconds=0.05),
    )
    with monkeypatch.context() as patch:
        patch.setattr(connection, "_tenant_database_registry", registry)
        db = await get_database()
        try:
            yield db
        finally:
            await drain_background_tasks()
            await registry.shutdown()


@pytest.mark.parametrize("fail_after_delete", [True, False])
async def test_experiment_deletion_commits_children_parent_and_cleanup_together(
    processing_tenant, cleanup_database, monkeypatch, fail_after_delete
):
    db = cleanup_database
    parent, child, other, part = [str(uuid4()) for _ in range(4)]
    owner = canonical_test_user_id(str(uuid4()))
    from agentflow_core.conversations import history_rebuilder
    from agentflow_core.result_cache.sources import CACHED_RESULTS_TABLE
    from agentflow_core.tenant_scope import current_tenant_id

    cached_id, unrelated_cached_id = ["cr_" + uuid4().hex[:12] for _ in range(2)]
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                Conversation(
                    id=parent,
                    owner_user_id=owner,
                    origin_type="agent_lab",
                    extra_metadata={"agent_lab": {"candidates": [{"conversation_id": child}]}},
                ),
                Conversation(
                    id=child,
                    owner_user_id=owner,
                    origin_type="agent_lab",
                    extra_metadata={"agent_lab": {"experiment_id": parent, "candidate_id": str(uuid4())}},
                ),
                Conversation(id=other, owner_user_id=owner, origin_type="user_chat"),
            ]
        )
        await session.flush()
        session.add(
            ConversationPart(id=part, conversation_id=child, part_type="user", seq=0, content="Owned experiment input")
        )
        await session.execute(
            sa.insert(CACHED_RESULTS_TABLE),
            [
                {"id": cached_id, "conversation_id": child, "data": {"owned": True}},
                {"id": unrelated_cached_id, "conversation_id": other, "data": {"owned": False}},
            ],
        )
    root_key = f"{processing_tenant}:{child}"
    sub_key = f"{root_key}:sub-agent:owned-agent:struct:1"
    other_key = f"{processing_tenant}:{other}"
    history_rebuilder._history_cache.set_local(root_key, {"history": ["owned root"]})
    history_rebuilder._sub_agent_history_cache.set_local(sub_key, {"history": ["owned child"]})
    history_rebuilder._history_cache.set_local(other_key, {"history": ["other conversation"]})
    scheduled = []
    apply_inline = outbox_service.schedule_outbox_apply

    async def defer_cleanup(outbox_id, handler, payload):
        if handler == outbox_contract.HANDLER_CLEANUP_DELETED_CONVERSATIONS:
            scheduled.append((outbox_id, handler, payload))
        else:
            await apply_inline(outbox_id, handler, payload)

    monkeypatch.setattr(conversation_service, "schedule_outbox_apply", defer_cleanup)
    enqueue = outbox_service.enqueue_outbox_in_session
    if fail_after_delete:

        async def reject_cleanup(*args):
            raise RuntimeError("cleanup intent unavailable")

        monkeypatch.setattr(conversation_service, "enqueue_outbox_in_session", reject_cleanup)
        with pytest.raises(RuntimeError, match="cleanup intent unavailable"):
            await ConversationService.delete_conversation(parent)
    else:
        assert await ConversationService.delete_conversation(parent) is True
    async with db.async_session_factory() as session:
        remaining = set(
            (await session.scalars(sa.select(Conversation.id).where(Conversation.id.in_([parent, child, other])))).all()
        )
        assert remaining == ({parent, child, other} if fail_after_delete else {other})
        assert (await session.get(ConversationPart, part) is not None) is fail_after_delete
        assert await session.scalar(
            sa.text("SELECT count(*) FROM persistence_outbox WHERE handler = :handler"),
            {"handler": outbox_contract.HANDLER_CLEANUP_DELETED_CONVERSATIONS},
        ) == (0 if fail_after_delete else 1)
    assert len(scheduled) == (0 if fail_after_delete else 1)
    if fail_after_delete:
        monkeypatch.setattr(conversation_service, "enqueue_outbox_in_session", enqueue)
    else:
        # Cleanup failure must leave a retryable durable row, without resurrecting data.
        invalidate = history_rebuilder.invalidate_history_caches
        monkeypatch.setattr(
            history_rebuilder, "invalidate_history_caches", AsyncMock(side_effect=RuntimeError("cache unavailable"))
        )
        assert await outbox_service.drain_outbox() == 0
        async with db.async_session_factory() as session:
            row = (
                await session.execute(
                    sa.text("SELECT attempts FROM persistence_outbox WHERE handler = :handler"),
                    {"handler": outbox_contract.HANDLER_CLEANUP_DELETED_CONVERSATIONS},
                )
            ).one()
            assert row.attempts == 1
            # A deleted conversation's cache rows go with it (FK ON DELETE CASCADE); another conversation's stay.
            assert set((await session.scalars(sa.select(CACHED_RESULTS_TABLE.c.id))).all()) == {unrelated_cached_id}
        monkeypatch.setattr(history_rebuilder, "invalidate_history_caches", invalidate)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE persistence_outbox SET next_retry_at = NOW() WHERE handler = :handler"),
                {"handler": outbox_contract.HANDLER_CLEANUP_DELETED_CONVERSATIONS},
            )
        token = current_tenant_id.set(None)
        try:
            # Outbox workers bind the tenant database, without a request principal/context.
            assert await outbox_service.drain_outbox() == 1
        finally:
            current_tenant_id.reset(token)
        async with db.async_session_factory() as session:
            assert set((await session.scalars(sa.select(CACHED_RESULTS_TABLE.c.id))).all()) == {unrelated_cached_id}
        assert await history_rebuilder._history_cache.get(root_key) is None
        assert await history_rebuilder._sub_agent_history_cache.get(sub_key) is None
        assert await history_rebuilder._history_cache.get(other_key) == {"history": ["other conversation"]}
        assert await ConversationService.delete_conversation(parent) is False


async def test_experiment_deletion_rejects_unrelated_candidate(processing_tenant):
    db = await get_database()
    parent, other = str(uuid4()), str(uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                Conversation(
                    id=parent,
                    origin_type="agent_lab",
                    extra_metadata={"agent_lab": {"candidates": [{"conversation_id": other}]}},
                ),
                Conversation(id=other, origin_type="user_chat"),
            ]
        )
    with pytest.raises(ValueError, match="does not belong"):
        await ConversationService.delete_conversation(parent)
    async with db.async_session_factory() as session:
        assert set(
            (await session.scalars(sa.select(Conversation.id).where(Conversation.id.in_([parent, other])))).all()
        ) == {parent, other}


async def test_tool_assignment_bulk_cost_and_override_semantics(processing_tenant):
    db = await get_database()
    ids = [str(uuid4()) for _ in range(20)]
    tool_id = uuid4()
    async with db.async_session_factory() as session, session.begin():
        session.add_all([Agent(id=id_, name=id_, is_system_agent=False) for id_ in ids])
        session.add(
            ToolModel(is_public=True, id=tool_id, name=f"bulk_{tool_id.hex}", source="custom", configuration={})
        )
    counts = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        counts.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        budgets = []
        for selected in [ids[:1], ids]:
            async with db.async_session_factory() as session, session.begin():
                before = len(counts)
                await AgentCatalogStore(db).assign_tool_to_agents(
                    selected, str(tool_id), session=session, overrides={"execution_timeout": 60}
                )
                budgets.append(len(counts) - before)
        assert budgets[0] == budgets[1]
        async with db.async_session_factory() as session, session.begin():
            await AgentCatalogStore(db).assign_tool_to_agents(ids, str(tool_id), session=session)
        async with db.async_session_factory() as session:
            rows = (await session.execute(sa.select(AgentTools).where(AgentTools.tool_id == tool_id))).scalars().all()
            assert {row.agent_id for row in rows} == set(ids)
            assert all(
                row.archived_at is None and row.assignment_source == "user" and row.config == {"execution_timeout": 60}
                for row in rows
            )
        # A missing target must roll back all updates in the caller's transaction.
        with pytest.raises(ValueError, match="agent not found"):
            async with db.async_session_factory() as session, session.begin():
                await AgentCatalogStore(db).assign_tool_to_agents(
                    [*ids, str(uuid4())], str(tool_id), session=session, overrides={}
                )
        async with db.async_session_factory() as session:
            assert (await session.scalars(sa.select(AgentTools.config).where(AgentTools.tool_id == tool_id))).all() == [
                {"execution_timeout": 60}
            ] * len(ids)
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)


async def test_parent_reconciliation_cost_counts_and_cycle_rollback(processing_tenant, processing_tool_catalog):
    db = await get_database()
    child = str(uuid4())
    parents = [str(uuid4()) for _ in range(20)]
    async with db.async_session_factory() as session, session.begin():
        session.add_all([Agent(id=id_, name=id_, is_system_agent=False) for id_ in [child, *parents]])
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        budgets = []
        for selected in [parents[:1], parents[1:]]:
            async with db.async_session_factory() as session, session.begin():
                before = len(statements)
                assert await AgentConfigurationService._set_parent_agent_ids_in_session(
                    session, child, selected
                ) == sorted(selected)
                budgets.append(len(statements) - before)
        # The second selection adds AND removes; only one extra bulk statement is needed.
        assert budgets[1] == budgets[0] + 1
        async with db.async_session_factory() as session:
            active = set(
                (
                    await session.scalars(
                        sa.select(AgentSubagents.parent_id).where(
                            AgentSubagents.child_id == child, AgentSubagents.live()
                        )
                    )
                ).all()
            )
            assert active == set(parents[1:])
            counts = dict(
                (await session.execute(sa.select(Agent.id, Agent.sub_agent_count).where(Agent.id.in_(parents)))).all()
            )
            assert counts == {id_: int(id_ in parents[1:]) for id_ in parents}
        with pytest.raises(ValueError, match="relationship cycle"):
            async with db.async_session_factory() as session, session.begin():
                await AgentConfigurationService._set_parent_agent_ids_in_session(session, parents[1], [child])
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    sa.select(sa.func.count()).select_from(AgentSubagents).where(AgentSubagents.parent_id == child)
                )
                == 0
            )
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)


@pytest.mark.parametrize("count", [1, 20])
async def test_deleted_conversation_cache_rows_go_with_the_conversation(processing_tenant, cleanup_database, count):
    from agentflow_core.result_cache.sources import CACHED_RESULTS_TABLE

    db = cleanup_database
    ids = [str(uuid4()) for _ in range(count)]
    kept = str(uuid4())
    kept_cached_id = "cr_" + uuid4().hex[:12]
    async with db.async_session_factory() as session, session.begin():
        session.add_all([Conversation(id=ident, origin_type="user_chat") for ident in [*ids, kept]])
        await session.flush()
        await session.execute(
            sa.insert(CACHED_RESULTS_TABLE),
            [{"id": "cr_" + uuid4().hex[:12], "conversation_id": ident, "data": {}} for ident in ids]
            + [{"id": kept_cached_id, "conversation_id": kept, "data": {}}],
        )
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.delete(Conversation).where(Conversation.id.in_(ids)))
    # cached_results.conversation_id is ON DELETE CASCADE: the rows are gone before cleanup runs.
    async with db.async_session_factory() as session:
        assert set((await session.scalars(sa.select(CACHED_RESULTS_TABLE.c.id))).all()) == {kept_cached_id}
    await outbox_service.enqueue_outbox(
        outbox_contract.HANDLER_CLEANUP_DELETED_CONVERSATIONS, {"conversation_ids": ids}, apply_inline=False
    )
    statements = []

    def record(_conn, _cursor, statement, _params, _context, _many):
        if "cached_results" in statement:
            statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await outbox_service.drain_outbox() == 1
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert statements == []
    async with db.async_session_factory() as session:
        assert set((await session.scalars(sa.select(CACHED_RESULTS_TABLE.c.id))).all()) == {kept_cached_id}
