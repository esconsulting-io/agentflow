"""Live retrieval-pipeline regressions: candidate pools, ranking, fusion, and final-stage neighbor expansion.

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
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.vector_store import new_knowledge_base_id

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

    async def prepare_model(self, _tenant_id: str) -> str:
        return "openai/text-embedding-3-small"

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


async def _fresh_database(tenant: str) -> PGVectorDB:
    return PGVectorDB(kb_id=await new_knowledge_base_id(tenant, name="retrieval-pipeline"))


async def _seed_documents(
    database: PGVectorDB,
    contents: list[str],
    embeddings: list[list[float]],
    *,
    document_id: str | None = None,
) -> None:
    document_id = document_id or uuid.uuid4().hex
    await database.add_document_chunks(
        document_id=document_id,
        chunks=[
            Document(
                id=f"seed-{document_id}-{index}",
                content=content,
                metadata={"chunk_index": index},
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
    contents: list[str],
) -> None:
    unit_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_documents(
        database,
        contents,
        [unit_embedding for _content in contents],
        document_id=document_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_mode", [None, "authenticated", "scoped-denial"])
async def test_live_semantic_mmr_uses_candidates_beyond_final_top_k(
    processing_tenant, principal_mode: str | None
) -> None:
    """Authenticated selection retains eligible candidates beyond the final result limit."""
    database = await _fresh_database(processing_tenant)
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
        kb = make_knowledge_base(name="live-mmr", description="test", source_paths=[], tenant="tenant-a")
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


@pytest.mark.asyncio
async def test_live_reranker_receives_the_full_candidate_pool(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    await _seed_documents(
        database,
        [f"retrieval candidate {index}" for index in range(9)],
        [[1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))] for _index in range(9)],
    )
    kb = make_knowledge_base(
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


@pytest.mark.asyncio
async def test_live_reranker_preserves_candidates_for_semantic_mmr(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_documents(
        database,
        [f"semantic candidate {index}" for index in range(15)],
        [query_embedding for _index in range(15)],
    )
    kb = make_knowledge_base(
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


@pytest.mark.asyncio
async def test_live_multi_kb_neighbors_remain_with_each_distinct_source(processing_tenant) -> None:
    database_a = await _fresh_database(processing_tenant)
    database_b = await _fresh_database(processing_tenant)
    shared_document_id = "shared-document"
    await _seed_document(
        database_a,
        document_id="a-distractor",
        contents=["target target target distractor from A"],
    )
    await _seed_document(
        database_a,
        document_id=shared_document_id,
        contents=["target shared answer from A", "neighbor only in A"],
    )
    await _seed_document(
        database_b,
        document_id=shared_document_id,
        contents=["target shared answer from B", "neighbor only in B"],
    )

    kb_a = make_knowledge_base(name="kb-a", description="test", source_paths=[], tenant="tenant-a")
    kb_a._vector_db = database_a
    kb_a._initialized = True
    kb_b = make_knowledge_base(name="kb-b", description="test", source_paths=[], tenant="tenant-a")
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


@pytest.mark.asyncio
async def test_live_multi_query_rrf_uses_the_request_rrf_k(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_document(
        database,
        document_id="alpha-document",
        contents=["alpha result"],
    )
    await _seed_document(
        database,
        document_id="beta-document",
        contents=["beta result"],
    )
    kb = make_knowledge_base(name="live-multi-query", description="test", source_paths=[], tenant="tenant-a")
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


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", ["keyword", "hybrid"])
async def test_live_cross_kb_rrf_preserves_distinct_stored_sources_and_request_k(
    processing_tenant, search_type: str
) -> None:
    database_a = await _fresh_database(processing_tenant)
    database_b = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_document(
        database_a,
        document_id="shared-policy",
        contents=["target policy requires manager approval"],
    )
    await _seed_document(
        database_b,
        document_id="shared-policy",
        contents=["target policy requires manager approval"],
    )
    kb_a = make_knowledge_base(name="rrf-kb-a", description="test", source_paths=[], tenant="tenant-a")
    kb_a._vector_db = database_a
    kb_a._initialized = True
    kb_b = make_knowledge_base(name="rrf-kb-b", description="test", source_paths=[], tenant="tenant-a")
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
        f"{database.kb_id}:{uuid.uuid5(uuid.NAMESPACE_URL, f'{database.kb_id}/shared-policy.txt').hex}:0"
        for database in (database_a, database_b)
    }
    assert all(
        result["chunk"]["content"] == "target policy requires manager approval" for result in response["results"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("alpha", "expected_content"),
    [(0.0, "alpha exact phrase"), (1.0, "unrelated semantic passage")],
)
async def test_live_hybrid_alpha_boundaries_exclude_zero_weight_branches(
    processing_tenant, alpha: float, expected_content: str
) -> None:
    database = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_documents(
        database,
        ["alpha exact phrase", "unrelated semantic passage"],
        [
            [0.0, 1.0, *([0.0] * (_EMBEDDING_DIM - 2))],
            query_embedding,
        ],
    )
    kb = make_knowledge_base(name="live-alpha", description="test", source_paths=[], tenant="tenant-a")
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


@pytest.mark.asyncio
async def test_live_explicit_rerank_fails_without_a_configured_reranker(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    await _seed_document(
        database,
        document_id="rerank-unconfigured",
        contents=["rerank contract test"],
    )
    kb = make_knowledge_base(name="live-no-reranker", description="test", source_paths=[], tenant="tenant-a")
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


@pytest.mark.asyncio
async def test_live_mmr_failure_is_not_replaced_with_unranked_results(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_document(
        database,
        document_id="mmr-failure",
        contents=["semantic failure target"],
    )
    kb = make_knowledge_base(name="live-mmr-failure", description="test", source_paths=[], tenant="tenant-a")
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


@pytest.mark.asyncio
async def test_live_neighbor_failure_is_not_replaced_with_unexpanded_results(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    await _seed_document(
        database,
        document_id="neighbor-failure",
        contents=["neighbor failure target", "neighbor failure context"],
    )
    kb = make_knowledge_base(name="live-neighbor-failure", description="test", source_paths=[], tenant="tenant-a")
    kb._vector_db = _FailingNeighborDatabase(database)
    kb._initialized = True

    with pytest.raises(SearchError, match="Neighboring chunk expansion failed"):
        await kb.search(
            "neighbor failure target",
            params=SearchParams(top_k=1, search_type="keyword", neighboring_chunks_count=1),
        )


@pytest.mark.asyncio
async def test_live_neighbor_count_honors_the_api_bound_of_ten(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    center_index = 10
    await _seed_document(
        database,
        document_id="neighbor-bound",
        contents=[
            "center retrieval target" if index == center_index else f"context chunk {index}" for index in range(21)
        ],
    )
    kb = make_knowledge_base(name="live-neighbor-bound", description="test", source_paths=[], tenant="tenant-a")
    kb._vector_db = database
    kb._initialized = True

    results = await kb.search(
        "center retrieval target",
        params=SearchParams(top_k=1, search_type="keyword", neighboring_chunks_count=10),
    )

    assert len(results) == 21
    assert {document.metadata["chunk_index"] for document in results} == set(range(21))


async def _seed_windowed_documents(database: PGVectorDB, strengths: dict[str, int]) -> None:
    """One three-chunk document per name whose middle chunk alone matches ``target``, ``strength`` times.

    The middle chunk's embedding leans toward the unit query by ``strength``; its neighbors are orthogonal to it.
    """
    orthogonal = [0.0, 1.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    for name, strength in strengths.items():
        await _seed_documents(
            database,
            [f"opening of {name}", " ".join(["target"] * strength) + f" answer in {name}", f"closing of {name}"],
            [orthogonal, [float(strength), 1.0, *([0.0] * (_EMBEDDING_DIM - 2))], orthogonal],
            document_id=name,
        )


def _kb_over(database: PGVectorDB, name: str, **settings) -> KnowledgeBase:
    kb = make_knowledge_base(name=name, description="test", source_paths=[], tenant="tenant-a", **settings)
    kb._vector_db = database
    kb._initialized = True
    return kb


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "winners"),
    [("keyword", ["doc-a", "doc-b"]), ("rerank", ["doc-c", "doc-b"]), ("mmr", ["doc-a", "doc-b"])],
)
async def test_live_neighbors_attach_only_to_final_winners(processing_tenant, mode: str, winners: list[str]) -> None:
    database = await _fresh_database(processing_tenant)
    strengths = {"doc-a": 3, "doc-b": 2, "doc-c": 1}
    await _seed_windowed_documents(database, strengths)
    kb = _kb_over(
        database,
        "live-final-neighbors",
        **({"reranker_model": "test/deterministic-reranker"} if mode == "rerank" else {}),
    )
    kb._embedder = _DeterministicEmbedder([1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))])
    if mode == "rerank":
        kb._reranker = _ReverseReranker()

    results = await kb.search(
        "target",
        params=SearchParams(
            top_k=2,
            search_type="semantic" if mode == "mmr" else "keyword",
            similarity_threshold=0.5,
            enable_mmr=mode == "mmr",
            mmr_lambda=1.0,
            rerank=mode == "rerank",
            neighboring_chunks_count=1,
        ),
    )

    primaries = [document.content for document in results if not document.metadata.get("is_context_chunk")]
    neighbors = {document.content for document in results if document.metadata.get("is_context_chunk")}
    assert primaries == [" ".join(["target"] * strengths[name]) + f" answer in {name}" for name in winners]
    assert neighbors == {f"{edge} of {name}" for name in winners for edge in ("opening", "closing")}


@pytest.mark.asyncio
async def test_live_multi_kb_neighbors_attach_only_to_fused_winners(processing_tenant) -> None:
    database_a = await _fresh_database(processing_tenant)
    database_b = await _fresh_database(processing_tenant)
    await _seed_windowed_documents(database_a, {"doc-a": 3})
    await _seed_windowed_documents(database_b, {"doc-d": 4, "doc-e": 3, "doc-f": 2, "doc-g": 1})

    response = await search_multiple_kbs(
        knowledge_bases=[_kb_over(database_a, "fused-a"), _kb_over(database_b, "fused-b")],
        params=SearchParams(
            query="target", top_k=4, search_type="keyword", enable_mmr=False, neighboring_chunks_count=1
        ),
        limit=4,
    )

    # Fused by per-KB rank: doc-a and doc-d lead their KBs, then doc-e and doc-f fill the limit and doc-g is cut.
    # Neighbors that entered fusion as ranked hits would take doc-e's and doc-f's places.
    chunks = [result["chunk"] for result in response["results"]]
    primaries = {chunk["content"] for chunk in chunks if not chunk["metadata"].get("is_context_chunk")}
    neighbors = {chunk["content"] for chunk in chunks if chunk["metadata"].get("is_context_chunk")}
    winners = {"doc-a": 3, "doc-d": 4, "doc-e": 3, "doc-f": 2}
    assert primaries == {" ".join(["target"] * strength) + f" answer in {name}" for name, strength in winners.items()}
    assert neighbors == {f"{edge} of {name}" for name in winners for edge in ("opening", "closing")}


@pytest.mark.asyncio
async def test_live_adjacent_winners_stay_primary_with_their_ranked_metadata(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_documents(
        database,
        ["opening context", "target target first answer", "target second answer", "closing context"],
        [query_embedding, query_embedding, query_embedding, [0.0, 1.0, *([0.0] * (_EMBEDDING_DIM - 2))]],
        document_id="adjacent",
    )
    kb = _kb_over(database, "live-adjacent-winners")
    kb._embedder = _DeterministicEmbedder(query_embedding)

    def params(window: int) -> SearchParams:
        return SearchParams(
            top_k=2, search_type="hybrid", enable_mmr=False, similarity_threshold=0.0, neighboring_chunks_count=window
        )

    ranked = await kb.search("target", params=params(0))
    expanded = await kb.search("target", params=params(1))

    assert [document.content for document in ranked] == ["target target first answer", "target second answer"]
    by_content = {document.content: document for document in expanded}
    for winner in ranked:
        emitted = by_content[winner.content].metadata
        assert not emitted.get("is_context_chunk")
        for key in ("score", "rrf_score", "fusion_sources"):
            assert emitted[key] == winner.metadata[key]
    neighbors = [document for document in expanded if document.metadata.get("is_context_chunk")]
    assert {document.content for document in neighbors} == {"opening context", "closing context"}
    assert all(document.metadata["score"] < ranked[-1].metadata["score"] for document in neighbors)


@pytest.mark.asyncio
async def test_live_single_kb_multi_search_keeps_the_reranked_order(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    await _seed_documents(
        database,
        [" ".join(["target"] * strength) + " passage" for strength in (1, 2, 3)],
        [[1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))] for _strength in (1, 2, 3)],
    )
    kb = _kb_over(database, "multi-search-order", reranker_model="test/deterministic-reranker")
    kb._reranker = _ReverseReranker()

    response = await search_multiple_kbs(
        knowledge_bases=[kb],
        params=SearchParams(query="target", top_k=3, search_type="keyword", rerank=True, enable_mmr=False),
        limit=3,
    )

    # Keyword rank orders the passages by strength (3, 2, 1); the reranker reverses that.
    assert [result["chunk"]["content"] for result in response["results"]] == [
        "target passage",
        "target target passage",
        "target target target passage",
    ]
    scores = [result["score"] for result in response["results"]]
    assert scores[0] > scores[1] > scores[2]


@pytest.mark.asyncio
@pytest.mark.parametrize(("matches", "returned", "truncated"), [(1, 1, False), (5, 5, False), (6, 5, True)])
async def test_live_multi_search_reports_truncation_only_when_the_limit_cut_matches(
    processing_tenant, matches: int, returned: int, truncated: bool
) -> None:
    database = await _fresh_database(processing_tenant)
    await _seed_documents(
        database,
        [f"guide section {index}" for index in range(matches)],
        [[1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))] for _index in range(matches)],
    )

    response = await search_multiple_kbs(
        knowledge_bases=[_kb_over(database, "multi-search-limit")],
        params=SearchParams(query="guide section", top_k=5, search_type="keyword", enable_mmr=False),
        limit=5,
    )

    assert len(response["results"]) == response["total_results"] == returned
    assert response["search_metadata"]["truncated"] is truncated
