"""Authorized catalog pages count documents only in the selected page."""

from datetime import datetime, timedelta, timezone
import uuid

from fastapi import Request, Response
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError
import agentflow_core.app.endpoints.knowledge_bases.list_get as endpoint
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.knowledge.catalog import list_knowledge_bases
from tests.fixtures.knowledge_bases import stored_config
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


async def test_authorized_kb_page_preserves_counts_and_bounds_chunk_reads(
    requires_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    assert db.engine is not None
    prefix = f"page-{uuid.uuid4().hex}"
    ids = [uuid.uuid4() for _ in range(34)]
    now = datetime.now(timezone.utc)
    captured: list[tuple[object, dict[str, object]]] = []

    def capture(_conn, _cursor, statement, _parameters, context, _many):
        if "chunk_count" in statement and "knowledge_bases" in statement:
            captured.append((context.compiled.statement, context.compiled_parameters[0]))

    async def get_database():
        return db

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with db.async_session_factory() as session:
            session.add_all(
                [
                    KnowledgeBaseModel(
                        id=id_,
                        name=f"{prefix}-{index:02}",
                        config=stored_config(),
                        is_public=index != 30,
                        available=index != 31,
                        published_at=sa.null() if index == 32 else now,
                        created_at=now - timedelta(minutes=index if index < 30 else -index),
                        owner_provider="fixture" if index == 33 else None,
                        owner_scope_type="team" if index == 33 else None,
                        owner_scope_id="other-team" if index == 33 else None,
                    )
                    for index, id_ in enumerate(ids)
                ]
            )
            await session.flush()
            for id_ in ids:
                await session.execute(
                    sa.text("""
                    INSERT INTO kb_documents
                        (id, kb_id, document_id, chunk_index, content, source_file, s3_key, embedding_model)
                    SELECT :prefix || '-' || :kb_id || '-' || i,
                        CAST(:kb_id AS uuid), :prefix || '-doc-' || (i % 2), i,
                        'Fixture content', 'fixture.txt', 'fixture/catalog.txt', 'openai/text-embedding-3-small'
                    FROM generate_series(1, 300) i
                """),
                    {"prefix": prefix, "kb_id": str(id_)},
                )
            await session.commit()
            await session.execute(sa.text("ANALYZE knowledge_bases"))
            await session.execute(sa.text("ANALYZE kb_documents"))
            await session.commit()

        # Only an omitted agent selector can enumerate the tenant catalog.
        with pytest.raises(ValueError, match="agent_id"):
            await list_knowledge_bases(db=db, agent_id="", scope=[str(ids[0])])
        assert not await list_knowledge_bases(db=db, agent_id="absent-agent", scope=[str(ids[0])])
        assert [row.id for row in await list_knowledge_bases(db=db, scope=[str(ids[0]), str(ids[32])])] == [str(ids[0])]

        monkeypatch.setattr(endpoint, "get_database", get_database)
        principal = authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|kb-page-reader"),
            tenant_name="kb-page-test",
            token_scopes=[],
        )
        request = Request({"type": "http", "headers": []})
        first_response = Response()
        first = await endpoint.list_knowledge_bases(
            request, first_response, principal, include_unavailable=False, limit=1, search=prefix
        )
        assert [row.id for row in first] == [str(ids[0])]
        captured.clear()
        result = await endpoint.list_knowledge_bases(
            request,
            Response(),
            principal,
            include_unavailable=False,
            limit=2,
            search=prefix,
            cursor=first_response.headers["X-Next-Cursor"],
        )
        assert [row.id for row in result] == [str(ids[1]), str(ids[2])]
        assert all(row.chunk_count == 300 and row.document_count == 2 for row in result)
        assert len(captured) == 1
        statement, params = captured.pop()
        async with db.async_session_factory() as session:
            plan = (
                await session.execute(sa.text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + str(statement)), params)
            ).scalar_one()[0]["Plan"]

        def chunk_rows(node):
            own = (
                node.get("Actual Rows", 0) * node.get("Actual Loops", 0)
                if node.get("Relation Name") == "kb_documents"
                else 0
            )
            return own + sum(chunk_rows(child) for child in node.get("Plans", []))

        # Chunk reads stay bounded by the page (2 rows) plus its one look-ahead row, not by the catalog.
        assert chunk_rows(plan) <= 3 * 300
        # The cursor is bound to its listing: another search cannot replay it.
        with pytest.raises(ApiError) as mismatched:
            await endpoint.list_knowledge_bases(
                request,
                Response(),
                principal,
                include_unavailable=False,
                limit=2,
                search=f"{prefix}-0",
                cursor=first_response.headers["X-Next-Cursor"],
            )
        assert mismatched.value.status_code == 400
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_(ids)))
            await session.commit()
        await db.close()


async def test_kb_pages_with_tied_created_at_are_stable_and_disjoint(
    requires_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KBs sharing one created_at (system KBs are seeded in one transaction) page by id."""
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    prefix = f"tie-{uuid.uuid4().hex}"
    # Insert in ascending id order so heap order is the reverse of the expected page order.
    ids = sorted(uuid.uuid4() for _ in range(9))
    created_at = datetime.now(timezone.utc)

    async def get_database():
        return db

    try:
        async with db.async_session_factory() as session:
            for index, id_ in enumerate(ids):
                session.add(
                    KnowledgeBaseModel(
                        id=id_,
                        name=f"{prefix}-{index:02}",
                        config=stored_config(),
                        is_public=True,
                        created_at=created_at,
                    )
                )
                await session.flush()
            await session.execute(
                sa.text("""
                    INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, source_file, s3_key,
                                              embedding_model)
                    SELECT :prefix || '-' || k.id || '-' || i, k.id, :prefix || '-doc-' || (i % 2), i,
                        'Fixture content', 'fixture.txt', 'fixture/catalog.txt', 'openai/text-embedding-3-small'
                    FROM knowledge_bases k, generate_series(1, 4) i
                    WHERE k.name LIKE :prefix || '-%'
                """),
                {"prefix": prefix},
            )
            await session.commit()
            await session.execute(sa.text("ANALYZE knowledge_bases"))
            await session.execute(sa.text("ANALYZE kb_documents"))
            await session.commit()

        monkeypatch.setattr(endpoint, "get_database", get_database)
        principal = authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|kb-page-reader"),
            tenant_name="kb-page-test",
            token_scopes=[],
        )
        request = Request({"type": "http", "headers": []})

        async def traverse(limit: int) -> list[str]:
            seen: list[str] = []
            cursor: str | None = None
            while True:
                response = Response()
                page = await endpoint.list_knowledge_bases(
                    request, response, principal, include_unavailable=False, limit=limit, search=prefix, cursor=cursor
                )
                assert all(row.chunk_count == 4 and row.document_count == 2 for row in page)
                seen.extend(row.id for row in page)
                cursor = response.headers.get("X-Next-Cursor")
                if cursor is None:
                    return seen

        expected = [str(id_) for id_ in sorted(ids, reverse=True)]
        for limit in (2, 4, len(ids)):
            assert await traverse(limit) == expected
            assert await traverse(limit) == expected
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_(ids)))
            await session.commit()
        await db.close()
