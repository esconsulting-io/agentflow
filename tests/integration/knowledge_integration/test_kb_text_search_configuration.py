"""Per-KB keyword dictionaries preserve English, source bytes, and hybrid scope."""

from contextlib import asynccontextmanager
import importlib
import json
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.knowledge_bases import router
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import KnowledgeBaseModel
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.multi_kb_search import search_multiple_kbs
from agentflow_core.knowledge.search_models import SearchParams
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.knowledge_integration.test_multi_kb_relevance import _BagOfWordsEmbedder

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def _migrate(db, operation):
    migration = importlib.import_module("agentflow_core.migrations.versions.0420_kb_text_search_configuration")

    def run(sync):
        context = MigrationContext.configure(sync)
        with context.begin_transaction(), Operations.context(context):
            getattr(migration, operation)()

    async with db.engine.connect() as connection:
        await connection.run_sync(run)
        await connection.commit()


async def test_populated_language_opt_in_search_index_and_ordinary_settings_are_bounded(processing_tenant, monkeypatch):
    db = await get_database()
    kbs = [
        make_knowledge_base(
            name=f"language-{uuid4()}", description="Language fixture", tenant=processing_tenant, is_public=True
        )
        for _ in range(3)
    ]
    for kb in kbs:
        await kb.save_to_database()
    english, french, simple = kbs
    ids = [kb.id for kb in kbs]
    try:
        async with db.async_session_factory() as session, session.begin():
            for kb in kbs:
                await session.execute(
                    sa.text("""
                    INSERT INTO kb_documents(id,kb_id,document_id,chunk_index,content,source_file,s3_key,
                                             embedding_model)
                    VALUES(:id,CAST(:kb AS uuid),'language-document',0,
                           'Le cheval rapide est disponible. on','language.txt',:key,
                           'openai/text-embedding-3-small')
                """),
                    {"id": kb.id + ":evidence", "kb": kb.id, "key": f"knowledge_bases/{kb.id}/language.txt"},
                )
            await session.execute(
                sa.text("""
                INSERT INTO kb_documents(id,kb_id,document_id,chunk_index,content,source_file,s3_key,embedding_model)
                SELECT :prefix||n,CAST(:kb AS uuid),:prefix||n,n,'Ordinary unrelated reference material',
                       'filler.txt',:key,'openai/text-embedding-3-small' FROM generate_series(1,2000) n
            """),
                {"prefix": english.id + ":", "kb": english.id, "key": f"knowledge_bases/{english.id}/filler.txt"},
            )
            original = (
                await session.execute(
                    sa.text("SELECT id,md5(content),xmin::text,content_tsvector::text FROM kb_documents ORDER BY id")
                )
            ).all()
            configs = (
                (await session.execute(sa.select(KnowledgeBaseModel.config).where(KnowledgeBaseModel.id.in_(ids))))
                .scalars()
                .all()
            )
            assert all("text_search_config" not in config for config in configs)
        await _migrate(db, "downgrade")
        await _migrate(db, "upgrade")
        async with db.async_session_factory() as session:
            assert (
                await session.execute(
                    sa.text("SELECT id,md5(content),xmin::text,content_tsvector::text FROM kb_documents ORDER BY id")
                )
            ).all() == original
            assert (
                await session.execute(sa.select(KnowledgeBaseModel.config).where(KnowledgeBaseModel.id.in_(ids)))
            ).scalars().all() == configs
        app = FastAPI()
        app.add_exception_handler(ApiError, api_error_handler)
        app.include_router(router, prefix="/api/v1")
        principal = authenticated_principal_fixture(
            user_id="language-admin", tenant_name=processing_tenant, token_scopes=["agentflow:admin"]
        )
        app.dependency_overrides[get_current_user] = lambda: principal
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for kb, language in ((french, "french"), (simple, "simple")):
                response = await client.patch(f"/api/v1/knowledge-bases/{kb.id}", json={"text_search_config": language})
                assert response.status_code == 200, response.text
            invalid = await client.patch(f"/api/v1/knowledge-bases/{english.id}", json={"text_search_config": "French"})
            assert invalid.status_code == 422
        async with db.async_session_factory() as session, session.begin():
            chunks_before = (await session.execute(sa.text("SELECT id,xmin::text FROM kb_documents ORDER BY id"))).all()
            plan = await session.scalar(
                sa.text("""
                EXPLAIN(ANALYZE,BUFFERS,FORMAT JSON) UPDATE knowledge_bases
                SET config=jsonb_set(config,'{tags}','["ordinary-settings"]') WHERE id=CAST(:id AS uuid)
            """),
                {"id": french.id},
            )
            assert all(
                trigger["Trigger Name"] != "kb_text_search_config_changed" for trigger in plan[0].get("Triggers", [])
            )
            assert (
                await session.execute(sa.text("SELECT id,xmin::text FROM kb_documents ORDER BY id"))
            ).all() == chunks_before
            updated_configs = (
                (await session.execute(sa.select(KnowledgeBaseModel.config).where(KnowledgeBaseModel.id.in_(ids))))
                .scalars()
                .all()
            )
            assert sorted(config["cache_fingerprint"] for config in updated_configs) == sorted(
                config["cache_fingerprint"] for config in configs
            )
            await session.execute(sa.text("ANALYZE kb_documents"))
        loaded = []
        for kb in kbs:
            current = await KnowledgeBase.load_from_database(kb.id)
            assert current is not None
            current._initialized = True
            current._embedder = _BagOfWordsEmbedder()
            loaded.append(current)
        from agentflow_core.knowledge.vectordb import pgvector_db

        original_connection = pgvector_db.tenant_asyncpg_connection
        plans = []

        @asynccontextmanager
        async def observe_connection():
            async with original_connection() as conn:

                class Measured:
                    def __getattr__(self, key):
                        return getattr(conn, key)

                    async def fetch(self, sql, *args):
                        if sql.startswith("WITH "):
                            plans.append(await conn.fetchval("EXPLAIN(ANALYZE,BUFFERS,FORMAT JSON) " + sql, *args))
                        return await conn.fetch(sql, *args)

                yield Measured()

        monkeypatch.setattr(pgvector_db, "tenant_asyncpg_connection", observe_connection)

        async def find(query, mode="keyword"):
            return await search_multiple_kbs(
                knowledge_bases=loaded,
                params=SearchParams(query=query, top_k=5, search_type=mode, similarity_threshold=0, enable_mmr=False),
            )

        plural = await find("chevaux")
        assert {doc["kb_id"] for doc in plural["results"]} == {french.id}
        stopword = await find("on")
        assert {doc["kb_id"] for doc in stopword["results"]} == {simple.id}
        hybrid = await find("chevaux", "hybrid")
        assert any(doc["kb_id"] == french.id for doc in hybrid["results"])
        assert "idx_kb_documents_language_fts" in json.dumps(plans)
        with pytest.raises(sa.exc.DBAPIError, match="Restore English"):
            await _migrate(db, "downgrade")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for kb in (french, simple):
                response = await client.patch(
                    f"/api/v1/knowledge-bases/{kb.id}", json={"text_search_config": "english"}
                )
                assert response.status_code == 200, response.text
        async with db.async_session_factory() as session:
            restored = (
                (await session.execute(sa.select(KnowledgeBaseModel.config).where(KnowledgeBaseModel.id.in_(ids))))
                .scalars()
                .all()
            )
            assert all("text_search_config" not in config for config in restored)
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id.in_(ids)))


async def test_upload_and_language_change_serialize_in_both_commit_orders(processing_tenant):
    """Concurrent publication never leaves an English row in a French/simple KB."""
    import asyncio

    import asyncpg

    from tests.fixtures.vector_store import tenant_asyncpg_dsn

    db = await get_database()
    kb = make_knowledge_base(name=f"language-race-{uuid4()}", tenant=processing_tenant)
    await kb.save_to_database()
    first = await asyncpg.connect(tenant_asyncpg_dsn())
    second = await asyncpg.connect(tenant_asyncpg_dsn())

    async def insert(conn, suffix):
        await conn.execute(
            "INSERT INTO kb_documents(id,kb_id,document_id,chunk_index,content,source_file,s3_key,embedding_model) "
            "VALUES($1,$2::uuid,$1,0,'Le cheval rapide','race.txt','race.txt',"
            "'openai/text-embedding-3-small')",
            kb.id + suffix,
            kb.id,
        )

    async def change(conn, language):
        await conn.execute(
            "UPDATE knowledge_bases SET config=jsonb_set(config,'{text_search_config}', $2::jsonb) WHERE id=$1::uuid",
            kb.id,
            json.dumps(language),
        )

    async def wait_for_lock(task):
        async with asyncio.timeout(3):
            while not await first.fetchval(
                "SELECT wait_event_type='Lock' FROM pg_stat_activity WHERE pid=$1", second.get_server_pid()
            ):
                assert not task.done(), "The concurrent operation bypassed the parent-row lock"
                await asyncio.sleep(0.01)

    pending = None
    try:
        async with first.transaction():
            await change(first, "french")
            pending = asyncio.create_task(insert(second, ":after-change"))
            await wait_for_lock(pending)
        await pending
        async with first.transaction():
            await insert(first, ":before-change")
            pending = asyncio.create_task(change(second, "simple"))
            await wait_for_lock(pending)
        await pending
        rows = await first.fetch("SELECT text_search_config::text FROM kb_documents WHERE kb_id=$1::uuid", kb.id)
        assert [row[0] for row in rows] == ["simple", "simple"]
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await first.close()
        await second.close()
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb.id))
