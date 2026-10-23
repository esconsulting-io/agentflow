"""Protect sidebar visibility, coherent totals, and bounded connection/query work."""

from datetime import datetime
import inspect
from uuid import uuid4

from fastapi.params import Param
import pytest
from sqlalchemy import event, text

from app.endpoints import conversations
from framework.agents.agent_factory import AgentFactory
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import (
    Agent,
    Conversation,
    ConversationGrant,
    ConversationPart,
    ConversationRun,
)
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


def endpoint_kwargs(call, **overrides):
    values = {
        name: value.default.default if isinstance(value.default, Param) else value.default
        for name, value in inspect.signature(call).parameters.items()
        if value.default is not inspect.Parameter.empty
    }
    return values | overrides


@pytest.mark.parametrize("size", [1, 50])
async def test_sidebar_reads_preserve_visibility_and_use_one_lease(processing_tenant, monkeypatch, size):
    db = await get_database()
    agent_id = str(uuid4())
    ids = [str(uuid4()) for _ in range(size)]
    principal = authenticated_principal_fixture(user_id="sidebar-reader", tenant_name=get_current_tenant())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"Sidebar{agent_id}", is_system_agent=False))
        await session.flush()
        for id in ids:
            session.add(
                Conversation(
                    id=id,
                    title="Sidebar",
                    agent_id=agent_id,
                    owner_user_id=principal.user_id,
                    origin_type="user_chat",
                    extra_metadata={},
                )
            )
        await session.flush()
        for id in ids:
            session.add(
                ConversationGrant(
                    id=str(uuid4()),
                    conversation_id=id,
                    grantee_type="user",
                    grantee_id=principal.user_id,
                    access_level="owner",
                    grant_source="owner",
                )
            )
            session.add(
                ConversationRun(id=str(uuid4()), conversation_id=id, status="running" if id == ids[0] else "completed")
            )
            for seq, values in enumerate(
                [
                    {"part_type": "user"},
                    {"part_type": "agent_text", "feedback": "thumbs_up"},
                    {"part_type": "agent_text", "feedback": "thumbs_down", "extra_metadata": {"hidden": True}},
                    {"part_type": "agent_text", "feedback": "thumbs_down", "parent_call_id": "child"},
                    {"part_type": "agent_text", "feedback": "thumbs_down", "replaced_at": datetime(2026, 1, 1)},
                ]
            ):
                session.add(ConversationPart(id=str(uuid4()), conversation_id=id, seq=seq, **values))
        await session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Sidebar read hydrated an execution graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(conversations, "get_agent_by_id", forbidden)
    engine = db.engine.sync_engine
    statements, leases = [], []

    def query(_conn, _cursor, statement, *_args):
        statements.append(statement)

    def checkout(*_args):
        leases.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        response = await conversations.list_all_conversations(
            **endpoint_kwargs(conversations.list_all_conversations, current_user=principal, agent_id=agent_id, limit=50)
        )
        assert response.total == size and len(response.conversations) == size
        assert len(statements) == 8 and len(leases) == 1
        assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
        assert engine.pool.checkedout() == 0
        for item in response.conversations:
            assert item.message_count == 2
            assert item.feedback_summary == {"positive": True, "negative": False}
            assert item.access_level == "owner"
            assert item.has_active_generation == (item.id == ids[0])
        statements.clear()
        leases.clear()
        counts = await conversations.count_conversation_inbox(
            **endpoint_kwargs(conversations.count_conversation_inbox, current_user=principal, agent_id=agent_id)
        )
        assert counts.all == size and len(statements) == 2 and len(leases) == 1
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE conversation_grants SET revoked_at=now() WHERE conversation_id=:id"), {"id": ids[0]}
            )
            await session.commit()
        response = await conversations.list_all_conversations(
            **endpoint_kwargs(conversations.list_all_conversations, current_user=principal, agent_id=agent_id)
        )
        assert response.total == size - 1 and ids[0] not in {item.id for item in response.conversations}
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)


async def test_sidebar_list_and_total_share_a_snapshot(processing_tenant, monkeypatch):
    db = await get_database()
    principal = authenticated_principal_fixture(user_id="snapshot-reader", tenant_name=get_current_tenant())
    id = str(uuid4())
    original = conversations.ConversationService.list_conversations

    async def intervening_writer(**kwargs):
        result = await original(**kwargs)
        async with db.async_session_factory() as writer:
            writer.add(
                Conversation(
                    id=id,
                    title="Concurrent",
                    owner_user_id=principal.user_id,
                    origin_type="user_chat",
                    extra_metadata={},
                )
            )
            await writer.flush()
            writer.add(
                ConversationGrant(
                    id=str(uuid4()),
                    conversation_id=id,
                    grantee_type="user",
                    grantee_id=principal.user_id,
                    access_level="owner",
                    grant_source="owner",
                )
            )
            await writer.commit()
        return result

    monkeypatch.setattr(conversations.ConversationService, "list_conversations", intervening_writer)
    first = await conversations.list_all_conversations(
        **endpoint_kwargs(conversations.list_all_conversations, current_user=principal)
    )
    assert first.total == 0 and first.conversations == []
    monkeypatch.setattr(conversations.ConversationService, "list_conversations", original)
    second = await conversations.list_all_conversations(
        **endpoint_kwargs(conversations.list_all_conversations, current_user=principal)
    )
    assert second.total == 1 and [item.id for item in second.conversations] == [id]


async def _seed_filter_agent(db):
    agent_id = str(uuid4())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"Snapshot{agent_id}", is_system_agent=False))
        await session.commit()
    return agent_id


def _commit_a_conversation_after_the_list_read(monkeypatch, db, principal, agent_id):
    original = conversations.ConversationService.list_conversations

    async def intervening_writer(**kwargs):
        result = await original(**kwargs)
        id = str(uuid4())
        async with db.async_session_factory() as writer:
            writer.add(
                Conversation(
                    id=id,
                    title="Concurrent",
                    agent_id=agent_id,
                    owner_user_id=principal.user_id,
                    origin_type="user_chat",
                    extra_metadata={},
                )
            )
            await writer.flush()
            writer.add(
                ConversationGrant(
                    id=str(uuid4()),
                    conversation_id=id,
                    grantee_type="user",
                    grantee_id=principal.user_id,
                    access_level="owner",
                    grant_source="owner",
                )
            )
            await writer.commit()
        return result

    monkeypatch.setattr(conversations.ConversationService, "list_conversations", intervening_writer)


async def test_agent_filtered_sidebar_list_and_total_share_a_snapshot(processing_tenant, monkeypatch):
    """Agent-filtered reads keep a consistent snapshot without catalog-revision admission."""
    db = await get_database()
    principal = authenticated_principal_fixture(user_id=f"snapshot-{uuid4()}", tenant_name=get_current_tenant())
    agent_id = await _seed_filter_agent(db)
    _commit_a_conversation_after_the_list_read(monkeypatch, db, principal, agent_id)

    response = await conversations.list_all_conversations(
        **endpoint_kwargs(conversations.list_all_conversations, current_user=principal, agent_id=agent_id)
    )

    assert (response.total, len(response.conversations)) == (0, 0)


@pytest.mark.parametrize("agent_filtered", [True, False])
async def test_agent_inbox_list_and_total_share_a_snapshot_on_one_lease(processing_tenant, monkeypatch, agent_filtered):
    db = await get_database()
    principal = authenticated_principal_fixture(user_id=f"snapshot-{uuid4()}", tenant_name=get_current_tenant())
    agent_id = await _seed_filter_agent(db)
    _commit_a_conversation_after_the_list_read(monkeypatch, db, principal, agent_id)
    engine = db.engine.sync_engine
    leases = []

    def checkout(*_args):
        leases.append(1)

    event.listen(engine, "checkout", checkout)
    try:
        response = await conversations.list_conversations(
            **endpoint_kwargs(
                conversations.list_conversations,
                current_user=principal,
                agent_id=agent_id if agent_filtered else None,
                include_total=True,
            )
        )
    finally:
        event.remove(engine, "checkout", checkout)

    assert (response.total, len(response.conversations), response.has_more) == (0, 0, False)
    # One lease for the handler, one for this test's intervening writer.
    assert len(leases) == 2
    assert engine.pool.checkedout() == 0


async def test_agent_filter_reports_an_unreadable_agent_row_as_registry_unavailable(processing_tenant):
    """An active agent row that AgentConfig rejects stays a retryable 503 on every agent-filtered read."""
    db = await get_database()
    agent_id = str(uuid4())
    principal = authenticated_principal_fixture(user_id="corrupt-agent-reader", tenant_name=get_current_tenant())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"Corrupt{agent_id}", is_system_agent=False))
        await session.flush()
        await session.execute(text("UPDATE agents SET llm_config='[]'::json WHERE id=:id"), {"id": agent_id})
        await session.commit()

    for call, extra in (
        (conversations.list_all_conversations, {}),
        (conversations.count_conversation_inbox, {}),
        (conversations.list_conversations, {"include_total": True}),
    ):
        with pytest.raises(AgentRegistryUnavailable):
            await call(**endpoint_kwargs(call, current_user=principal, agent_id=agent_id, **extra))
    assert db.engine.sync_engine.pool.checkedout() == 0
