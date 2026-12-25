"""Attached cards share source/index counts and file policy with the linked overview."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_async_session, get_current_tenant, get_database
from agentflow_core.database.migration_models import Agent, AgentKnowledgeBases, KBDocumentModel, KnowledgeBaseModel
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.plugins.contracts import ScopeRef
from tests.fixtures.api_client import authenticated_client
from tests.fixtures.knowledge_bases import make_knowledge_base, stored_config
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_kb_management_catalog import _assert_retained_source_counts
from tests.integration.test_kb_source_inventory import _with_denials

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

# Agent load, assigned-KB list, catalog facts, and the agents on those KBs; an empty list stops after the KB list.
ATTACHED_CARD_STATEMENTS = 4
EMPTY_LIST_STATEMENTS = 2
CARD_FIELDS = ("id", "name", "description", "available", "file_count", "chunk_count")


def _card(summary: dict) -> dict:
    return {field: summary[field] for field in CARD_FIELDS}


@pytest.fixture
async def owned_count_kb(requires_database):
    """Own only test rows in the existing migrated database; never provision infrastructure."""
    tenant = get_current_tenant()
    kb = make_knowledge_base(
        name=f"source-count-{uuid4()}",
        description="Owned count consistency regression",
        tenant=tenant,
        owner_scope=ScopeRef(provider="fake", scope_type="account", scope_id="athens"),
    )
    await kb.save_to_database(published=True)
    owner = authenticated_principal_fixture(user_id=f"auth0|count-owner-{uuid4()}", tenant_name=tenant)
    agent_id = f"kb-count-reader-{uuid4()}"
    async with get_async_session() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
        await session.flush()
        session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=UUID(kb.id)))
        await session.commit()
    yield SimpleNamespace(kb=kb, database=kb.vector_db, owner=owner, agent_id=agent_id)
    await kb.close()
    async with get_async_session() as session:
        await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
        await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == UUID(kb.id)))
        await session.commit()


async def _agent_request(owned, principal, *, include_unavailable=False):
    async with authenticated_client(principal) as client:
        return await client.get(
            f"/api/v1/agents/{owned.agent_id}/knowledge-bases",
            params={"include_unavailable": include_unavailable},
        )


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
    assert [_card(item) for item in response.json()] == [
        {
            "id": owned.kb.id,
            "name": owned.kb.name,
            "description": owned.kb.description,
            "available": True,
            "file_count": source_count + 2,
            "chunk_count": 1,
        }
    ]
    assert len(statements) == ATTACHED_CARD_STATEMENTS, statements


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
        KnowledgeBaseModel(id=key, name=f"count-{index:02}", config=stored_config(), is_public=True)
        for index, key in enumerate(ids)
    ]
    try:
        async with get_async_session() as session:
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
            session.add_all(rows)
            await session.flush()
            session.add_all([AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=key) for key in ids[:kb_count]])
            archived = AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=ids[-1], archived_at=datetime.now(UTC))
            session.add(archived)
            if kb_count:
                for index, document_id in enumerate(["sales-guide", "sales-guide", "pricing-guide"]):
                    session.add(
                        KBDocumentModel(
                            embedding_model=DEFAULT_EMBEDDING_MODEL,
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
        statements = []

        def record(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)

        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
        try:
            response = await _agent_request(SimpleNamespace(agent_id=agent_id), principal)
        finally:
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
        assert response.status_code == 200, response.text
        result = response.json()
        assert [item["id"] for item in result] == [str(key) for key in ids[:kb_count]]
        assert [(item["file_count"], item["chunk_count"]) for item in result] == (
            [(2, 3)] + [(0, 0)] * (kb_count - 1) if kb_count else []
        )
        assert len(statements) == (ATTACHED_CARD_STATEMENTS if kb_count else EMPTY_LIST_STATEMENTS), statements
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
                denied_response = await _agent_request(SimpleNamespace(agent_id=agent_id), denied_principal)
            finally:
                sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
            assert denied_response.status_code == 200, denied_response.text
            denied = denied_response.json()
            assert [item["id"] for item in denied] == [str(key) for key in ids[1:kb_count]]
            assert [(item["file_count"], item["chunk_count"]) for item in denied] == [(0, 0)] * (kb_count - 1)
            assert len(statements) == (ATTACHED_CARD_STATEMENTS if kb_count > 1 else EMPTY_LIST_STATEMENTS), statements
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_(ids)))
            await session.commit()


async def test_paused_assigned_kb_metadata_is_admin_only_and_still_obeys_signed_scope(requires_database):
    tenant = get_current_tenant()
    agent_id = f"paused-kb-reader-{uuid4()}"
    kb_id = uuid4()
    kb_name = f"Paused audit KB {kb_id}"
    owned = SimpleNamespace(agent_id=agent_id)
    admin = authenticated_principal_fixture(
        user_id="paused-kb-admin", tenant_name=tenant, token_scopes=("agentflow:admin",)
    )
    reader = authenticated_principal_fixture(user_id="paused-kb-reader", tenant_name=tenant)
    try:
        async with get_async_session() as session:
            session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False))
            session.add(
                KnowledgeBaseModel(id=kb_id, name=kb_name, config=stored_config(), available=False, is_public=True)
            )
            await session.flush()
            session.add(AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=kb_id))
            await session.commit()
        ordinary = await _agent_request(owned, admin)
        assert ordinary.status_code == 200
        assert ordinary.json() == []
        management = await _agent_request(owned, admin, include_unavailable=True)
        assert management.status_code == 200, management.text
        assert [_card(item) for item in management.json()] == [
            {
                "id": str(kb_id),
                "name": kb_name,
                "description": None,
                "available": False,
                "file_count": 0,
                "chunk_count": 0,
            }
        ]
        forbidden = await _agent_request(owned, reader, include_unavailable=True)
        assert forbidden.status_code == 403
        denied = await _agent_request(
            owned, _with_denials(admin, [str(kb_id)], resource_type="knowledge_base"), include_unavailable=True
        )
        assert denied.status_code == 200, denied.text
        assert denied.json() == []
    finally:
        async with get_async_session() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_id))
            await session.commit()


async def test_archived_knowledge_base_link_is_hidden_and_reassigning_restores_the_row(
    _legacy_lifecycle_database, processing_tool_catalog, owned_count_kb
):
    """Fails when a knowledge base link removed through the catalog (which sets ``archived_at``) still reaches a
    reader, including the agent's KB search scope, when assigning the knowledge base again does not restore the same
    row, or when the legacy ``is_active`` stops following ``archived_at`` (CQ-093)."""
    from agentflow_core.catalog.evaluation_config_integrity import configuration_fingerprint
    from agentflow_core.knowledge.catalog import list_knowledge_bases
    from agentflow_core.knowledge.kb_lookup import list_agent_knowledge_base_records

    owned = owned_count_kb
    db = await get_database()
    kb_id, agent_id = owned.kb.id, owned.agent_id

    async def readers() -> list[object]:
        refs = await AgentAssignmentStore(db).get_agent_refs_by_kb([kb_id])
        return [
            await AgentAssignmentStore(db).get_knowledge_bases(agent_id),
            (await AgentAssignmentStore(db).get_knowledge_bases_by_agent_ids([agent_id])).get(agent_id, []),
            [ref.id for ref in refs.get(kb_id, [])],
            [entry.id for entry in await list_knowledge_bases(db=db, agent_id=agent_id)],
            [str(record.id) for record in await list_agent_knowledge_base_records(agent_id=agent_id, kb_ids=None)],
        ]

    async def stored() -> tuple[bool, bool, object]:
        async with get_async_session() as session:
            row = (
                await session.execute(
                    sa.text(
                        "SELECT archived_at IS NULL AS live, is_active, created_at FROM agent_knowledge_bases "
                        "WHERE agent_id = :agent_id AND knowledge_base_id = CAST(:kb_id AS uuid)"
                    ),
                    {"agent_id": agent_id, "kb_id": kb_id},
                )
            ).one()
        return row.live, row.is_active, row.created_at

    live = [[kb_id], [kb_id], [agent_id], [kb_id], [kb_id]]
    # Assign through the catalog first so its tool-requirement convergence is in the baseline fingerprint.
    assert await AgentCatalogStore(db).assign_knowledge_base(agent_id, kb_id)
    assert await readers() == live
    live_flag, legacy, created_at = await stored()
    assert (live_flag, legacy) == (True, True)
    fingerprint = await configuration_fingerprint(agent_id, "kb-link-reader")

    assert await AgentCatalogStore(db).unassign_knowledge_base(agent_id, kb_id)
    assert await readers() == [[]] * 5
    assert await stored() == (False, False, created_at)
    assert await configuration_fingerprint(agent_id, "kb-link-reader") != fingerprint

    assert await AgentCatalogStore(db).assign_knowledge_base(agent_id, kb_id)
    assert await readers() == live
    assert await stored() == (True, True, created_at)
    assert await configuration_fingerprint(agent_id, "kb-link-reader") == fingerprint
