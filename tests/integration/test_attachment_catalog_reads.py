"""Attachment reads preserve live visibility without constructing execution graphs."""

import asyncio
from contextlib import suppress
from uuid import uuid4

from fastapi import HTTPException
import pytest
import sqlalchemy as sa
from sqlalchemy import delete, event, update

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.endpoints import attachments, document_viewer
from agentflow_core.database.attachment_store import AttachmentStore
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import Agent, Attachment, Conversation, ConversationGrant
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
        session.add(
            Conversation(id=conversation_id, origin_type="user_chat", agent_id=agent_id, owner_user_id=user.user_id)
        )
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
            await session.execute(delete(Conversation).where(Conversation.agent_id == agent_id))
            await session.execute(delete(Agent).where(Agent.id == agent_id))
            await session.commit()


def attachment_row(agent_id, suffix, user_id, *, conversation_id=None):
    return Attachment(
        id=str(uuid4()),
        conversation_id=conversation_id,
        filename=f"narrow-{suffix}.txt",
        file_type=".txt",
        file_size=12,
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
        "cursor": None,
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
        await session.execute(update(Agent).where(Agent.id == agent_id).values(archived_at=sa.func.now()))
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
    original = AttachmentStore.count_attachments
    inserted = False

    async def insert_concurrently() -> None:
        async with db.async_session_factory() as writer:
            writer.add(attachment_row(agent_id, suffix, user.user_id))
            await writer.commit()

    async def intervening_count(*args, **kwargs):
        nonlocal inserted
        if not inserted:
            inserted = True
            # A concurrent upload is another request, so it commits on its own task.
            await asyncio.create_task(insert_concurrently())
        return await original(*args, **kwargs)

    monkeypatch.setattr(AttachmentStore, "count_attachments", intervening_count)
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

    async def content(file_id, *, tenant, metadata, source_text=False):
        assert file_id == row.id and tenant == user.tenant_name and metadata["file_id"] == row.id
        assert source_text is False
        assert db.engine.sync_engine.pool.checkedout() == 0
        return {"metadata": metadata, "content": {"text": "Fixture text", "summary": "Fixture"}}

    monkeypatch.setattr(attachments, "get_attachment_content", content)
    monkeypatch.setattr(document_viewer, "get_attachment_content", content)
    detail = await attachments.get_attachment_details(id=agent_id, file_id=row.id, current_user=user)
    assert detail.metadata.file_id == row.id and detail.content.text_preview == "Fixture text"
    view = await document_viewer.get_attachment_document_view(agent_id=agent_id, file_id=row.id, current_user=user)
    assert view.content == "Fixture text"
    from agentflow_core.storage import s3_service

    class ContentStore:
        async def download_file(self, key, *, return_content):
            assert key == f"fixture/{suffix}.txt" and return_content is True
            assert db.engine.sync_engine.pool.checkedout() == 0
            return b"Fixture text"

    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: ContentStore())
    monkeypatch.setattr("agentflow_core.app.endpoints.attachments.get_s3_service", lambda _tenant: ContentStore())
    response = await attachments.download_attachment(id=agent_id, file_id=row.id, current_user=user)
    assert response.body == b"Fixture text"
    universal = await attachments.download_universal_attachment(
        file_id=row.id, artifact_id=None, message_id=None, current_user=user
    )
    assert universal.body == response.body and universal.headers == response.headers
    assert db.engine.sync_engine.pool.checkedout() == 0


@pytest.mark.parametrize("size", [1, 25])
@pytest.mark.parametrize("linked", [False, True])
async def test_chat_attachment_batch_has_one_lease_and_bounded_queries(attachment_catalog, monkeypatch, size, linked):
    from agentflow_core.app.endpoints import attachment_access

    db, agent_id, conversation_id, suffix, user = attachment_catalog
    conversation_ids = [conversation_id, *(str(uuid4()) for _ in range(size - 1))] if linked else [None] * size
    rows = [attachment_row(agent_id, suffix, user.user_id, conversation_id=value) for value in conversation_ids]
    async with db.async_session_factory() as session:
        if linked:
            session.add_all(
                [
                    Conversation(id=value, origin_type="user_chat", agent_id=agent_id, owner_user_id=user.user_id)
                    for value in conversation_ids[1:]
                ]
            )
            await session.flush()
            session.add_all(
                [
                    ConversationGrant(
                        id=str(uuid4()),
                        conversation_id=value,
                        grantee_type="user",
                        grantee_id=user.user_id,
                        access_level="owner",
                        grant_source="owner",
                    )
                    for value in conversation_ids[1:]
                ]
            )
        session.add_all(rows)
        await session.commit()
    engine = db.engine.sync_engine
    queries, checkouts = [], []

    def query(_connection, _cursor, sql, *_args):
        queries.append(sql)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        ids = [row.id for row in rows]
        metadata = await attachment_access.gather_authorized_attachment_metadata_by_file_id(ids, user)
        assert list(metadata) == ids
        assert all(metadata[row.id]["conversation_id"] == row.conversation_id for row in rows)
        assert len(queries) == (2 if linked else 1)
        assert len(checkouts) == 1 and engine.pool.checkedout() == 0
        queries.clear()
        checkouts.clear()
        assert await attachment_access.gather_authorized_attachment_metadata_by_file_id([], user) == {}
        assert not queries and not checkouts
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)

    async def content(_ids, *, authorized_metadata_by_file_id, **_kwargs):
        assert engine.pool.checkedout() == 0
        assert list(authorized_metadata_by_file_id) == ids
        return [{"content": "Fixture text"} for _ in ids]

    monkeypatch.setattr(attachment_access, "gather_attachment_contents", content)
    assert len(await attachment_access.gather_authorized_attachment_contents(ids, user)) == size
    if linked:
        async with db.async_session_factory() as session:
            await session.execute(delete(ConversationGrant).where(ConversationGrant.conversation_id == conversation_id))
            await session.commit()
        with pytest.raises(HTTPException) as revoked:
            await attachment_access.gather_authorized_attachment_contents(ids, user)
        assert revoked.value.status_code == 404
    else:
        missing = str(uuid4())
        with pytest.raises(HTTPException) as absent:
            await attachment_access.gather_authorized_attachment_contents([*ids[:-1], missing], user)
        assert absent.value.status_code == 404
    assert engine.pool.checkedout() == 0


async def test_chat_attachment_batch_checks_each_conversation_and_partition(attachment_catalog):
    from agentflow_core.app.endpoints import attachment_access
    from agentflow_core.context.tool_context import current_auth_principal

    db, agent_id, conversation_id, suffix, user = attachment_catalog
    owned = attachment_row(agent_id, suffix, user.user_id)
    linked = attachment_row(agent_id, suffix, user.user_id, conversation_id=conversation_id)
    hidden = attachment_row(agent_id, suffix, "another-uploader")
    async with db.async_session_factory() as session:
        session.add_all([owned, linked, hidden])
        await session.execute(
            update(Conversation).where(Conversation.id == conversation_id).values(scope_partition_key="agent_lab:test")
        )
        await session.commit()
    for partition, allowed in (("agent_lab:other", False), ("agent_lab:test", True)):
        principal = authenticated_principal_fixture(
            identity=user.identity,
            tenant_name=user.tenant_name,
            token_use="runtime_session",
            token_claims={"scope_partition": partition, "scope_partition_enforced": True},
        )
        token = current_auth_principal.set(principal)
        try:
            if allowed:
                assert (
                    len(
                        await attachment_access.gather_authorized_attachment_metadata_by_file_id(
                            [owned.id, linked.id], principal
                        )
                    )
                    == 2
                )
            else:
                with pytest.raises(HTTPException) as partition_denied:
                    await attachment_access.gather_authorized_attachment_metadata_by_file_id(
                        [owned.id, linked.id], principal
                    )
                assert partition_denied.value.status_code == 404
        finally:
            current_auth_principal.reset(token)
    with pytest.raises(HTTPException) as uploader_denied:
        await attachment_access.gather_authorized_attachment_metadata_by_file_id([owned.id, hidden.id], user)
    assert uploader_denied.value.status_code == 404
    assert db.engine.sync_engine.pool.checkedout() == 0


async def test_chat_attachment_batch_cancellation_returns_lease_and_allows_next_read(attachment_catalog, monkeypatch):
    import asyncio

    from sqlalchemy import text

    from agentflow_core.app.endpoints import attachment_access

    db, agent_id, _conversation_id, suffix, user = attachment_catalog
    row = attachment_row(agent_id, suffix, user.user_id)
    async with db.async_session_factory() as session:
        session.add(row)
        await session.commit()
    original = AttachmentStore.get_attachments_by_ids
    started = asyncio.Event()

    async def stalled_batch(store, file_ids, *, session):
        await original(store, file_ids, session=session)
        started.set()
        await session.execute(text("SELECT pg_sleep(10)"))
        raise AssertionError("Cancelled read continued")

    monkeypatch.setattr(AttachmentStore, "get_attachments_by_ids", stalled_batch)
    task = asyncio.create_task(attachment_access.gather_authorized_attachment_metadata_by_file_id([row.id], user))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        monkeypatch.setattr(AttachmentStore, "get_attachments_by_ids", original)
    assert (await attachment_access.gather_authorized_attachment_metadata_by_file_id([row.id], user))[row.id][
        "file_id"
    ] == row.id
    assert db.engine.sync_engine.pool.checkedout() == 0


async def test_attachment_filename_queries_treat_like_characters_as_literal(attachment_catalog):
    db, agent_id, _conversation_id, suffix, user = attachment_catalog
    names = ("literal_.txt", "literalX.txt", "percent%.txt", "percentX.txt", "slash\\name.txt", "slashXname.txt")
    async with db.async_session_factory() as session:
        for name in names:
            row = attachment_row(agent_id, suffix, user.user_id)
            row.filename = name
            session.add(row)
        await session.commit()
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.middleware.auth import get_current_user

    application = FastAPI()
    application.include_router(attachments.universal_router, prefix="/api/v1")
    application.dependency_overrides[get_current_user] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application), base_url="http://test") as client:
        for query, expected in (("LITERAL_", "literal_.txt"), ("%", "percent%.txt"), ("\\", "slash\\name.txt")):
            response = await client.get("/api/v1/attachments", params={"query": query, "file_type": ".txt"})
            assert response.status_code == 200, response.text
            assert response.json()["total_count"] == 1
            assert [row["original_name"] for row in response.json()["attachments"]] == [expected]


async def test_universal_attachment_bytes_and_content_follow_live_message_reference(attachment_catalog, monkeypatch):
    from datetime import datetime, timezone

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.middleware.auth import get_current_principal, get_current_user
    from agentflow_core.database.base import ATTACHMENT_REFERENCE_IDS_METADATA_KEY
    from agentflow_core.database.migration_models import ConversationPart
    from agentflow_core.storage import s3_service

    db, agent_id, conversation_id, suffix, user = attachment_catalog
    row = attachment_row(agent_id, suffix, "another-uploader")
    message_id = str(uuid4())
    async with db.async_session_factory() as session, session.begin():
        session.add(row)
        session.add(
            ConversationPart(
                id=message_id,
                conversation_id=conversation_id,
                seq=1,
                part_type="user",
                content="Copied attachment",
                extra_metadata={ATTACHMENT_REFERENCE_IDS_METADATA_KEY: [row.id]},
                enrichment_data={"attachments": [{"file_id": row.id}]},
            )
        )
    storage_reads = []

    class Storage:
        async def download_file(self, key, *, return_content):
            assert db.engine.sync_engine.pool.checkedout() == 0
            storage_reads.append(key)
            return b"Scoped attachment bytes"

    async def content(file_id, *, tenant, metadata, source_text=False):
        assert file_id == row.id and tenant == user.tenant_name
        return {"metadata": metadata, "content": {"text": "Scoped attachment text", "summary": "Fixture"}}

    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: Storage())
    monkeypatch.setattr("agentflow_core.app.endpoints.attachments.get_s3_service", lambda _tenant: Storage())
    monkeypatch.setattr(document_viewer, "get_attachment_content", content)
    app = FastAPI()
    app.include_router(attachments.universal_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_principal] = lambda: user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = f"/api/v1/attachments/{row.id}"
        refused = await client.get(url + "/download")
        assert refused.status_code == 404 and storage_reads == []
        downloaded = await client.get(url + "/download", params={"message_id": message_id})
        assert downloaded.status_code == 200 and downloaded.content == b"Scoped attachment bytes"
        viewed = await client.get(url + "/content", params={"message_id": message_id})
        assert viewed.status_code == 200 and viewed.json()["content"] == "Scoped attachment text"
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ConversationPart)
                .where(ConversationPart.id == message_id)
                .values(replaced_at=datetime.now(timezone.utc).replace(tzinfo=None))
            )
        for action in ("download", "content"):
            denied = await client.get(url + "/" + action, params={"message_id": message_id})
            assert denied.status_code == 404
        assert storage_reads == [f"fixture/{suffix}.txt"]
