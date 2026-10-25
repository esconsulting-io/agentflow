"""Attachment reads preserve live visibility without constructing execution graphs."""

from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import delete, event, update

from app.endpoints import attachments, document_viewer
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_current_tenant, get_database
from framework.database.migration_models import Agent, Attachment, Conversation, ConversationGrant
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def attachment_catalog(processing_tenant):
    db = await get_database()
    agent_id, conversation_id, suffix = (str(uuid4()) for _ in range(3))
    user = authenticated_principal_fixture(user_id=f"attachment-reader-{suffix}", tenant_name=get_current_tenant())
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=f"AttachmentRead{suffix}", is_system_agent=False))
        await session.flush()
        session.add(Conversation(id=conversation_id, agent_id=agent_id, owner_user_id=user.user_id))
        await session.flush()
        session.add(
            ConversationGrant(
                id=str(uuid4()),
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=user.user_id,
                access_level="owner",
                grant_source="owner",
            )
        )
        await session.commit()
    try:
        yield db, agent_id, conversation_id, suffix, user
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                delete(Attachment).where(Attachment.extra_metadata["agent_id"].as_string() == agent_id)
            )
            await session.execute(delete(Conversation).where(Conversation.id == conversation_id))
            await session.execute(delete(Agent).where(Agent.id == agent_id))
            await session.commit()


def attachment_row(agent_id, suffix, user_id, *, conversation_id=None):
    return Attachment(
        id=str(uuid4()),
        conversation_id=conversation_id,
        filename=f"narrow-{suffix}.txt",
        file_type=".txt",
        file_size=12,
        file_path="owned-local-fixture",
        extra_metadata={
            "agent_id": agent_id,
            "uploaded_by_user_id": user_id,
            "estimated_tokens": 3,
            "summary": "Fixture",
            "s3_key": f"fixture/{suffix}.txt",
        },
    )


async def list_page(user, agent_id, suffix, *, universal=False, conversation_id=None, offset=0):
    kwargs = {
        "current_user": user,
        "conversation_id": conversation_id,
        "query": f"narrow-{suffix}",
        "file_type": ".txt",
        "file_types": None,
        "size_category": "small",
        "limit": 20,
        "offset": offset,
    }
    if universal:
        return await attachments.list_universal_attachments(**kwargs)
    return await attachments.list_attachments(id=agent_id, **kwargs)


@pytest.mark.parametrize("size", [1, 50])
async def test_attachment_catalog_bounded_reads_and_fresh_visibility(attachment_catalog, monkeypatch, size):
    db, agent_id, conversation_id, suffix, user = attachment_catalog
    owned = [attachment_row(agent_id, suffix, user.user_id) for _ in range(size)]
    linked = attachment_row(agent_id, suffix, "another-uploader", conversation_id=conversation_id)
    hidden = attachment_row(agent_id, suffix, "another-uploader")
    async with db.async_session_factory() as session:
        session.add_all([*owned, linked, hidden])
        await session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Attachment metadata reads constructed an executable graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(attachments, "get_agent_by_id", forbidden)
    engine = db.engine.sync_engine
    statements, checkouts = [], []

    def query(_connection, _cursor, statement, *_args):
        statements.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        for universal, target_conversation in (
            (False, None),
            (True, None),
            (False, conversation_id),
            (True, conversation_id),
        ):
            statements.clear()
            checkouts.clear()
            page = await list_page(user, agent_id, suffix, universal=universal, conversation_id=target_conversation)
            expected = 1 if target_conversation else size + 1
            assert page.total_count == expected
            assert len(page.attachments) == min(expected, 20)
            assert hidden.id not in {item.file_id for item in page.attachments}
            assert len(checkouts) == 1
            assert len(statements) == (2 + (0 if universal else 1) + bool(target_conversation))
            assert all(sql.lstrip().upper().startswith("SELECT") for sql in statements)
            assert engine.pool.checkedout() == 0
        empty = await list_page(user, agent_id, suffix, offset=size + 2)
        assert empty.attachments == [] and empty.total_count == size + 1
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)

    async with db.async_session_factory() as session:
        await session.execute(delete(ConversationGrant).where(ConversationGrant.conversation_id == conversation_id))
        await session.commit()
    assert (await list_page(user, agent_id, suffix)).total_count == size
    with pytest.raises(HTTPException) as denied:
        await list_page(user, agent_id, suffix, conversation_id=conversation_id)
    assert denied.value.status_code == 404
    async with db.async_session_factory() as session:
        await session.execute(update(Agent).where(Agent.id == agent_id).values(is_active=False))
        await session.commit()
    with pytest.raises(HTTPException) as inactive:
        await list_page(user, agent_id, suffix)
    assert inactive.value.status_code == 404
    assert engine.pool.checkedout() == 0


@pytest.mark.parametrize("universal", [False, True])
async def test_attachment_page_and_total_share_snapshot(attachment_catalog, monkeypatch, universal):
    db, agent_id, _conversation_id, suffix, user = attachment_catalog
    first = attachment_row(agent_id, suffix, user.user_id)
    async with db.async_session_factory() as session:
        session.add(first)
        await session.commit()
    original = db.count_attachments
    inserted = False

    async def intervening_count(*args, **kwargs):
        nonlocal inserted
        if not inserted:
            inserted = True
            async with db.async_session_factory() as writer:
                writer.add(attachment_row(agent_id, suffix, user.user_id))
                await writer.commit()
        return await original(*args, **kwargs)

    monkeypatch.setattr(db, "count_attachments", intervening_count)
    page = await list_page(user, agent_id, suffix, universal=universal)
    assert [item.file_id for item in page.attachments] == [first.id]
    assert page.total_count == 1
    fresh = await list_page(user, agent_id, suffix, universal=universal)
    assert len(fresh.attachments) == fresh.total_count == 2
    assert db.engine.sync_engine.pool.checkedout() == 0


async def test_attachment_details_viewer_and_download_release_before_content(attachment_catalog, monkeypatch):
    db, agent_id, _conversation_id, suffix, user = attachment_catalog
    row = attachment_row(agent_id, suffix, user.user_id)
    async with db.async_session_factory() as session:
        session.add(row)
        await session.commit()

    async def forbidden(*args, **kwargs):
        raise AssertionError("Attachment read constructed an executable graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden)
    monkeypatch.setattr(attachments, "get_agent_by_id", forbidden)

    async def content(file_id, *, tenant, metadata):
        assert file_id == row.id and tenant == user.tenant_name and metadata["file_id"] == row.id
        assert db.engine.sync_engine.pool.checkedout() == 0
        return {"metadata": metadata, "content": {"text": "Fixture text", "summary": "Fixture"}}

    monkeypatch.setattr(attachments, "get_attachment_content", content)
    monkeypatch.setattr(document_viewer, "get_attachment_content", content)
    detail = await attachments.get_attachment_details(id=agent_id, file_id=row.id, current_user=user)
    assert detail["metadata"]["file_id"] == row.id and detail["content"]["text_preview"] == "Fixture text"
    view = await document_viewer.get_attachment_document_view(agent_id=agent_id, file_id=row.id, current_user=user)
    assert view["content"] == "Fixture text"
    from framework.services import s3_service

    class ContentStore:
        async def download_file(self, key, *, return_content):
            assert key == f"fixture/{suffix}.txt" and return_content is True
            assert db.engine.sync_engine.pool.checkedout() == 0
            return b"Fixture text"

    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: ContentStore())
    response = await attachments.download_attachment(id=agent_id, file_id=row.id, current_user=user)
    assert response.body == b"Fixture text"
    assert db.engine.sync_engine.pool.checkedout() == 0
