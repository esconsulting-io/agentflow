"""Live retrieval-pipeline regressions for candidate-pool sizing.

These tests use real PostgreSQL/pgvector tables and the real KnowledgeBase
search path. The deterministic local embedder and reranker only replace paid
provider calls; they do not replace storage, search, result processing, MMR,
or the reranker contract under test.
"""

from __future__ import annotations

import os
import uuid

import pytest

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.context.tool_context import current_auth_principal
from framework.knowledge.base import Document
from framework.knowledge.exceptions import SearchError
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.knowledge,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.fixture(autouse=True)
def _pin_embedding_model_for_storage_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep retrieval-pipeline tests independent of tenant policy storage."""
    from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

    async def _prepare_model(_self, _tenant_id: str | None) -> str:
        return DEFAULT_EMBEDDING_MODEL

    monkeypatch.setattr(LiteLLMEmbedder, "prepare_model", _prepare_model)


_EMBEDDING_DIM = 16


class _DeterministicEmbedder:
    def __init__(self, query_embedding: list[float]) -> None:
        self.query_embedding = query_embedding

    async def embed_queries(self, queries: list[str]) -> list[list[float]]:
        return [list(self.query_embedding) for _query in queries]

    async def embed_query(self, _query: str) -> list[float]:
        return list(self.query_embedding)


class _ReverseReranker:
    def __init__(self) -> None:
        self.seen_documents: list[Document] = []
        self.requested_top_n: int | None = None

    async def rerank(self, _query: str, documents: list[Document], top_n: int | None = None) -> list[Document]:
        self.seen_documents = list(documents)
        self.requested_top_n = top_n
        reranked = list(reversed(documents))
        return reranked[:top_n] if top_n is not None else reranked


class _FailingMMREmbeddingDatabase:
    def __init__(self, database: PGVectorDB) -> None:
        self.database = database

    async def search(self, **kwargs):
        return await self.database.search(**kwargs)

    async def fetch_embeddings_by_ids(self, _ids: list[str]) -> dict[str, list[float]]:
        raise RuntimeError("stored embedding service unavailable")


class _FailingNeighborDatabase:
    def __init__(self, database: PGVectorDB) -> None:
        self.database = database

    async def search(self, **kwargs):
        return await self.database.search(**kwargs)

    async def fetch_neighbor_chunks_batch(self, _requests):
        raise RuntimeError("neighbor storage unavailable")


def _database_url() -> str:
    return os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")


async def _fresh_database() -> PGVectorDB:
    database = PGVectorDB(
        dsn=_database_url(),
        table_name=f"test_retrieval_pipeline_{uuid.uuid4().hex[:12]}",
        kb_id=str(uuid.uuid4()),
        embedding_dim=_EMBEDDING_DIM,
    )
    await database._bootstrap()
    return database


async def _seed_documents(
    database: PGVectorDB,
    contents: list[str],
    embeddings: list[list[float]],
    *,
    document_id: str | None = None,
    document_uuid: str | None = None,
) -> None:
    document_uuid = document_uuid or uuid.uuid4().hex
    document_id = document_id or document_uuid
    await database.add_document_chunks(
        document_id=document_id,
        chunks=[
            Document(
                id=f"seed-{document_id}-{index}",
                content=content,
                metadata={"document_uuid": document_uuid, "chunk_index": index},
            )
            for index, content in enumerate(contents)
        ],
        embeddings=embeddings,
        file_hash=uuid.uuid4().hex,
        source_file=f"{document_id}.txt",
        s3_key=f"knowledge_bases/{database.kb_id}/{document_id}.txt",
    )


async def _seed_document(
    database: PGVectorDB,
    *,
    document_id: str,
    document_uuid: str,
    contents: list[str],
) -> None:
    unit_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_documents(
        database,
        contents,
        [unit_embedding for _content in contents],
        document_id=document_id,
        document_uuid=document_uuid,
    )


async def _drop_test_table(database: PGVectorDB) -> None:
    await database._ensure_pool()
    async with database._pool.acquire() as connection:
        await connection.execute(f"DROP TABLE IF EXISTS {database.table_name}")
    await database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_mode", [None, "authenticated", "scoped-denial"])
async def test_live_semantic_mmr_uses_candidates_beyond_final_top_k(principal_mode: str | None) -> None:
    """Authenticated selection retains eligible candidates beyond the final result limit."""
    database = await _fresh_database()
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    principal_token = current_auth_principal.set(None)
    try:
        if principal_mode is not None:
            current_auth_principal.set(
                authenticated_principal_fixture(
                    user_id=canonical_test_user_id(str(uuid.uuid4())),
                    tenant_name="tenant-a",
                    runtime_provider="external",
                    runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
                    runtime_context={
                        "effectiveConfigDetail": {
                            "resourceDecisions": [
                                {
                                    "version": "v1",
                                    "resource_type": "managed_file",
                                    "resource_id": f"{database.kb_id}/denied",
                                    "strategy": "partitioned",
                                    "binding_action": "remove",
                                    "enabled": False,
                                    "scope_type": "account",
                                    "scope_id": "account-1",
                                    "registered": True,
                                }
                            ]
                            if principal_mode == "scoped-denial"
                            else []
                        }
                    },
                )
            )
        await _seed_documents(
            database,
            ["primary topic", "near duplicate", "distinct topic", "secondary topic"],
            [
                query_embedding,
                [0.99, 0.01, *([0.0] * (_EMBEDDING_DIM - 2))],
                [0.0, 1.0, *([0.0] * (_EMBEDDING_DIM - 2))],
                [0.9, 0.4, *([0.0] * (_EMBEDDING_DIM - 2))],
            ],
        )
        if principal_mode == "scoped-denial":
            await _seed_documents(
                database,
                ["denied topic"],
                [query_embedding],
                document_id="denied",
            )
        kb = KnowledgeBase(name="live-mmr", description="test", source_paths=[], tenant="tenant-a")
        kb._id = database.kb_id
        kb._vector_db = database
        kb._embedder = _DeterministicEmbedder(query_embedding)
        kb._initialized = True

        results = await kb.search(
            "topic",
            params=SearchParams(
                top_k=2,
                search_type="semantic",
                similarity_threshold=0.0,
                enable_mmr=True,
                mmr_lambda=0.1,
            ),
        )

        assert [document.content for document in results] == ["primary topic", "distinct topic"]
    finally:
        current_auth_principal.reset(principal_token)
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_reranker_receives_the_full_candidate_pool() -> None:
    database = await _fresh_database()
    try:
        await _seed_documents(
            database,
            [f"retrieval candidate {index}" for index in range(9)],
            [[1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))] for _index in range(9)],
        )
        kb = KnowledgeBase(
            name="live-reranker",
            description="test",
            source_paths=[],
            tenant="tenant-a",
            reranker_model="test/deterministic-reranker",
            reranker_top_n=10,
        )
        reranker = _ReverseReranker()
        kb._vector_db = database
        kb._reranker = reranker
        kb._initialized = True

        results = await kb.search(
            "retrieval candidate",
            params=SearchParams(top_k=3, search_type="keyword", rerank=True, enable_mmr=False),
        )

        assert len(reranker.seen_documents) == 9
        assert reranker.requested_top_n == 10
        assert [document.metadata["chunk_index"] for document in results] == [8, 7, 6]
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_reranker_preserves_candidates_for_semantic_mmr() -> None:
    database = await _fresh_database()
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    try:
        await _seed_documents(
            database,
            [f"semantic candidate {index}" for index in range(15)],
            [query_embedding for _index in range(15)],
        )
        kb = KnowledgeBase(
            name="live-reranker-mmr",
            description="test",
            source_paths=[],
            tenant="tenant-a",
            reranker_model="test/deterministic-reranker",
        )
        reranker = _ReverseReranker()
        kb._vector_db = database
        kb._embedder = _DeterministicEmbedder(query_embedding)
        kb._reranker = reranker
        kb._initialized = True

        results = await kb.search(
            "semantic candidate",
            params=SearchParams(top_k=5, search_type="semantic", rerank=True, similarity_threshold=0.0),
        )

        assert len(reranker.seen_documents) == 15
        assert reranker.requested_top_n == 15
        assert len(results) == 5
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_multi_kb_neighbors_remain_with_each_distinct_source() -> None:
    database_a = await _fresh_database()
    database_b = await _fresh_database()
    try:
        shared_document_id = "shared-document"
        shared_document_uuid = "shared-document-uuid"
        await _seed_document(
            database_a,
            document_id="a-distractor",
            document_uuid="a-distractor-uuid",
            contents=["target target target distractor from A"],
        )
        await _seed_document(
            database_a,
            document_id=shared_document_id,
            document_uuid=shared_document_uuid,
            contents=["target shared answer from A", "neighbor only in A"],
        )
        await _seed_document(
            database_b,
            document_id=shared_document_id,
            document_uuid=shared_document_uuid,
            contents=["target shared answer from B", "neighbor only in B"],
        )

        kb_a = KnowledgeBase(name="kb-a", description="test", source_paths=[], tenant="tenant-a")
        kb_a._vector_db = database_a
        kb_a._initialized = True
        kb_b = KnowledgeBase(name="kb-b", description="test", source_paths=[], tenant="tenant-a")
        kb_b._vector_db = database_b
        kb_b._initialized = True

        response = await search_multiple_kbs(
            knowledge_bases=[kb_a, kb_b],
            params=SearchParams(
                query="target",
                top_k=3,
                search_type="keyword",
                enable_mmr=False,
                neighboring_chunks_count=1,
            ),
            limit=3,
        )

        by_content = {result["chunk"]["content"]: result for result in response["results"]}
        assert len(response["results"]) == len(by_content) == 5
        for kb, contents in (
            (kb_a, ["target target target distractor from A", "target shared answer from A", "neighbor only in A"]),
            (kb_b, ["target shared answer from B", "neighbor only in B"]),
        ):
            for content in contents:
                assert by_content[content]["kb_id"] == str(kb.id)
                assert by_content[content]["kb_name"] == kb.name
    finally:
        await _drop_test_table(database_a)
        await _drop_test_table(database_b)


@pytest.mark.asyncio
async def test_live_multi_query_rrf_uses_the_request_rrf_k() -> None:
    database = await _fresh_database()
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    try:
        await _seed_document(
            database,
            document_id="alpha-document",
            document_uuid="alpha-document-uuid",
            contents=["alpha result"],
        )
        await _seed_document(
            database,
            document_id="beta-document",
            document_uuid="beta-document-uuid",
            contents=["beta result"],
        )
        kb = KnowledgeBase(name="live-multi-query", description="test", source_paths=[], tenant="tenant-a")
        kb._vector_db = database
        kb._embedder = _DeterministicEmbedder(query_embedding)
        kb._initialized = True

        results = await kb.search(
            "alpha",
            params=SearchParams(
                top_k=2,
                search_type="keyword",
                enable_mmr=False,
                rrf_k=1,
                precomputed_queries=["alpha", "beta"],
                precomputed_primary_query="alpha",
            ),
        )

        assert [document.metadata["score"] for document in results] == [0.5, 0.5]
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", ["keyword", "hybrid"])
async def test_live_cross_kb_rrf_preserves_distinct_stored_sources_and_request_k(search_type: str) -> None:
    database_a = await _fresh_database()
    database_b = await _fresh_database()
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    try:
        await _seed_document(
            database_a,
            document_id="shared-policy",
            document_uuid="shared-document-uuid",
            contents=["target policy requires manager approval"],
        )
        await _seed_document(
            database_b,
            document_id="shared-policy",
            document_uuid="shared-document-uuid",
            contents=["target policy requires manager approval"],
        )
        kb_a = KnowledgeBase(name="rrf-kb-a", description="test", source_paths=[], tenant="tenant-a")
        kb_a._vector_db = database_a
        kb_a._initialized = True
        kb_b = KnowledgeBase(name="rrf-kb-b", description="test", source_paths=[], tenant="tenant-a")
        kb_b._vector_db = database_b
        kb_b._initialized = True
        embedder = _DeterministicEmbedder(query_embedding)
        kb_a._embedder = kb_b._embedder = embedder

        response = await search_multiple_kbs(
            knowledge_bases=[kb_a, kb_b],
            params=SearchParams(query="target policy", top_k=2, search_type=search_type, rrf_k=1, enable_mmr=False),
            limit=2,
        )

        assert [result["score"] for result in response["results"]] == [0.5, 0.5]
        assert {result["chunk"]["id"] for result in response["results"]} == {
            f"{database_a.kb_id}:shared-document-uuid:0",
            f"{database_b.kb_id}:shared-document-uuid:0",
        }
        assert all(
            result["chunk"]["content"] == "target policy requires manager approval" for result in response["results"]
        )
    finally:
        await _drop_test_table(database_a)
        await _drop_test_table(database_b)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alpha", "expected_content"),
    [(0.0, "alpha exact phrase"), (1.0, "unrelated semantic passage")],
)
async def test_live_hybrid_alpha_boundaries_exclude_zero_weight_branches(alpha: float, expected_content: str) -> None:
    database = await _fresh_database()
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    try:
        await _seed_documents(
            database,
            ["alpha exact phrase", "unrelated semantic passage"],
            [
                [0.0, 1.0, *([0.0] * (_EMBEDDING_DIM - 2))],
                query_embedding,
            ],
        )
        kb = KnowledgeBase(name="live-alpha", description="test", source_paths=[], tenant="tenant-a")
        kb._vector_db = database
        kb._embedder = _DeterministicEmbedder(query_embedding)
        kb._initialized = True

        results = await kb.search(
            "alpha exact phrase",
            params=SearchParams(
                top_k=2,
                search_type="hybrid",
                similarity_threshold=0.8,
                alpha=alpha,
                enable_mmr=False,
            ),
        )

        assert [document.content for document in results] == [expected_content]
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_explicit_rerank_fails_without_a_configured_reranker() -> None:
    database = await _fresh_database()
    try:
        await _seed_document(
            database,
            document_id="rerank-unconfigured",
            document_uuid="rerank-unconfigured-uuid",
            contents=["rerank contract test"],
        )
        kb = KnowledgeBase(name="live-no-reranker", description="test", source_paths=[], tenant="tenant-a")
        kb._vector_db = database
        kb._initialized = True

        with pytest.raises(SearchError, match="rerank=True requested"):
            await kb.search(
                "rerank contract",
                params=SearchParams(top_k=1, search_type="keyword", rerank=True, enable_mmr=False),
            )
        with pytest.raises(SearchError, match="rerank=True requested"):
            await kb.search(
                "no matching document",
                params=SearchParams(top_k=1, search_type="keyword", rerank=True, enable_mmr=False),
            )
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_mmr_failure_is_not_replaced_with_unranked_results() -> None:
    database = await _fresh_database()
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    try:
        await _seed_document(
            database,
            document_id="mmr-failure",
            document_uuid="mmr-failure-uuid",
            contents=["semantic failure target"],
        )
        kb = KnowledgeBase(name="live-mmr-failure", description="test", source_paths=[], tenant="tenant-a")
        kb._vector_db = _FailingMMREmbeddingDatabase(database)
        kb._embedder = _DeterministicEmbedder(query_embedding)
        kb._initialized = True

        with pytest.raises(SearchError, match="MMR reranking failed"):
            await kb.search(
                "semantic failure",
                params=SearchParams(
                    top_k=1,
                    search_type="semantic",
                    similarity_threshold=0.0,
                    enable_mmr=True,
                ),
            )
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_neighbor_failure_is_not_replaced_with_unexpanded_results() -> None:
    database = await _fresh_database()
    try:
        await _seed_document(
            database,
            document_id="neighbor-failure",
            document_uuid="neighbor-failure-uuid",
            contents=["neighbor failure target", "neighbor failure context"],
        )
        kb = KnowledgeBase(name="live-neighbor-failure", description="test", source_paths=[], tenant="tenant-a")
        kb._vector_db = _FailingNeighborDatabase(database)
        kb._initialized = True

        with pytest.raises(SearchError, match="Neighboring chunk expansion failed"):
            await kb.search(
                "neighbor failure target",
                params=SearchParams(top_k=1, search_type="keyword", neighboring_chunks_count=1),
            )
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_live_neighbor_count_honors_the_api_bound_of_ten() -> None:
    database = await _fresh_database()
    try:
        center_index = 10
        await _seed_document(
            database,
            document_id="neighbor-bound",
            document_uuid="neighbor-bound-uuid",
            contents=[
                "center retrieval target" if index == center_index else f"context chunk {index}" for index in range(21)
            ],
        )
        kb = KnowledgeBase(name="live-neighbor-bound", description="test", source_paths=[], tenant="tenant-a")
        kb._vector_db = database
        kb._initialized = True

        results = await kb.search(
            "center retrieval target",
            params=SearchParams(top_k=1, search_type="keyword", neighboring_chunks_count=10),
        )

        assert len(results) == 21
        assert {document.metadata["chunk_index"] for document in results} == set(range(21))
    finally:
        await _drop_test_table(database)
