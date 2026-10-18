"""Attached cards share source/index counts and file policy with the linked overview."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi import Request
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.endpoints import knowledge_bases_catalog as catalog
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import get_async_session, get_current_tenant, get_database
from framework.database.migration_models import Agent, AgentKnowledgeBases, KBDocumentModel, KnowledgeBaseModel
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_kb_management_catalog import _assert_retained_source_counts
from tests.integration.test_kb_source_inventory import _with_denials

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def owned_count_kb(requires_database, monkeypatch):
    """Own only test rows in the existing migrated database; never provision infrastructure."""
    tenant = get_current_tenant()
    kb = KnowledgeBase(
        name=f"source-count-{uuid4()}",
        description="Owned count consistency regression",
        tenant=tenant,
        owner_scope=ScopeRef(provider="fake", scope_type="account", scope_id="athens"),
    )
    await kb.save_to_database(is_active=True)
    await kb.vector_db._bootstrap()
    owner = authenticated_principal_fixture(user_id=f"auth0|count-owner-{uuid4()}", tenant_name=tenant)
    agent_id = f"kb-count-reader-{uuid4()}"
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.flush()
        session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=UUID(kb.id)))
        await session.commit()
    monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=SimpleNamespace(_db_agent_id=agent_id)))
    yield SimpleNamespace(kb=kb, database=kb.vector_db, owner=owner, agent_id=agent_id)
    await kb.close()
    async with get_async_session() as session:
        await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
        await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == UUID(kb.id)))
        await session.commit()


async def _agent_request(owned, principal):
    async def authenticated_user():
        return principal

    app.dependency_overrides[get_current_user] = authenticated_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get(f"/api/v1/agents/{owned.agent_id}/knowledge-bases")
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.parametrize("source_count", [1, 128])
async def test_attached_cards_match_catalog_and_overview_for_failed_empty_and_denied_files(
    owned_count_kb, monkeypatch, source_count
):
    owned = owned_count_kb

    async def forbid_initialization(*_args, **_kwargs):
        raise AssertionError("Reading counts must not initialize or ingest an index")

    monkeypatch.setattr(KnowledgeBase, "initialize", forbid_initialization)
    # Exercise the existing real publication/catalog/overview regression with these owned rows.
    await _assert_retained_source_counts((owned.kb, owned.database), owned.owner, source_count)
    principal = _with_denials(owned.owner, [f"{owned.kb.id}/hidden-id", "Hidden pricing.pdf", "hidden/path.pdf"])
    db = await get_database()
    statements = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await _agent_request(owned, principal)
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert response.status_code == 200, response.text
    assert response.json() == [
        {
            "id": owned.kb.id,
            "name": owned.kb.name,
            "description": owned.kb.description,
            "file_count": source_count + 2,
            "chunk_count": 1,
        }
    ]
    assert len(statements) == 2, statements


@pytest.mark.parametrize("kb_count", [0, 1, 8])
async def test_attached_counts_use_one_bulk_read_after_assignment_and_kb_denials(
    requires_database, monkeypatch, kb_count
):
    tenant = get_current_tenant()
    db = await get_database()
    principal = authenticated_principal_fixture(user_id=f"auth0|bulk-count-{uuid4()}", tenant_name=tenant)
    agent_id = f"kb-count-reader-{uuid4()}"
    ids = [uuid4() for _ in range(kb_count + 2)]
    rows = [
        KnowledgeBaseModel(id=key, name=f"count-{index:02}", config={}, is_public=True) for index, key in enumerate(ids)
    ]
    try:
        async with get_async_session() as session:
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
            session.add_all(rows)
            await session.flush()
            session.add_all([AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=key) for key in ids[:kb_count]])
            session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=ids[-1], is_active=False))
            if kb_count:
                for index, document_id in enumerate(["sales-guide", "sales-guide", "pricing-guide"]):
                    session.add(
                        KBDocumentModel(
                            id=uuid4().hex,
                            kb_id=ids[0],
                            document_id=document_id,
                            chunk_index=index,
                            content="Published legacy evidence",
                            source_file=f"{document_id}.md",
                            s3_key=f"knowledge_bases/{ids[0]}/{document_id}.md",
                        )
                    )
            await session.commit()
        monkeypatch.setattr(catalog, "get_agent_by_id", AsyncMock(return_value=SimpleNamespace(_db_agent_id=agent_id)))
        statements = []

        def record(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            result = await catalog.get_agent_knowledge_bases(
                request=Request({"type": "http", "headers": []}),
                id=agent_id,
                current_user=principal,
            )
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        assert [item["id"] for item in result] == [str(key) for key in ids[:kb_count]]
        assert [(item["file_count"], item["chunk_count"]) for item in result] == (
            [(2, 3)] + [(0, 0)] * (kb_count - 1) if kb_count else []
        )
        assert len(statements) == (2 if kb_count else 1), statements
        if kb_count:
            async with get_async_session() as session:
                await session.execute(
                    sa.update(KnowledgeBaseModel)
                    .where(KnowledgeBaseModel.id.in_(ids))
                    .values(owner_provider="fake", owner_scope_type="account", owner_scope_id="athens")
                )
                await session.commit()
            statements.clear()
            denied_principal = _with_denials(principal, [str(ids[0])], resource_type="knowledge_base")
            sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
            try:
                denied = await catalog.get_agent_knowledge_bases(
                    request=Request({"type": "http", "headers": []}),
                    id=agent_id,
                    current_user=denied_principal,
                )
            finally:
                sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            assert [item["id"] for item in denied] == [str(key) for key in ids[1:kb_count]]
            assert [(item["file_count"], item["chunk_count"]) for item in denied] == [(0, 0)] * (kb_count - 1)
            assert len(statements) == (2 if kb_count > 1 else 1), statements
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_(ids)))
            await session.commit()
