"""Live retrieval-pipeline regressions: candidate pools, ranking, fusion, and final-stage neighbor expansion.

These tests use real PostgreSQL/pgvector tables and the real knowledge-base
search path. The deterministic local embedder and reranker only replace paid
provider calls; they do not replace storage, search, result processing, MMR,
or the reranker contract under test.
"""

from __future__ import annotations

from dataclasses import replace
import uuid

import pytest

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.connection import require_resolved_tenant_name
from agentflow_core.knowledge import multi_kb_search
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.multi_kb_search import search_knowledge_bases, search_multiple_kbs
from agentflow_core.knowledge.search_models import SearchParams
from agentflow_core.knowledge.vectordb import pgvector_db
from agentflow_core.knowledge.vectordb.pgvector_db import PGVectorDB
from agentflow_core.knowledge_errors import SearchError
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.vector_store import new_knowledge_base_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


@pytest.fixture(autouse=True)
def _pin_embedding_model_for_storage_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep retrieval-pipeline tests independent of tenant policy storage."""
    from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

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


async def _search(kb: KnowledgeBase, query: str, *, params: SearchParams) -> list[Document]:
    search = await search_knowledge_bases([kb], replace(params, query=query), limit=params.top_k)
    return search.documents


async def _fresh_database(tenant: str, embedding_model: str = DEFAULT_EMBEDDING_MODEL) -> PGVectorDB:
    return PGVectorDB(
        embedding_model=embedding_model, kb_id=await new_knowledge_base_id(tenant, name="retrieval-pipeline")
    )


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
                    tenant_name=require_resolved_tenant_name(),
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

        results = await _search(
            kb,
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

    results = await _search(
        kb,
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
        [[1.0, index / 15.0, *([0.0] * (_EMBEDDING_DIM - 2))] for index in range(15)],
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

    results = await _search(
        kb,
        "semantic candidate",
        params=SearchParams(top_k=5, search_type="semantic", rerank=True, similarity_threshold=0.0, mmr_lambda=1.0),
    )

    assert len(reranker.seen_documents) == 15
    assert reranker.requested_top_n == 15
    assert [document.content for document in results] == [f"semantic candidate {index}" for index in range(14, 9, -1)]


@pytest.mark.asyncio
async def test_live_mixed_model_mmr_keeps_fused_relevance_instead_of_comparing_cosines(processing_tenant) -> None:
    """Default semantic MMR must not replace model-independent fusion relevance with inflated model scores."""
    database_a = await _fresh_database(processing_tenant, "test/model-a")
    database_b = await _fresh_database(processing_tenant, "test/model-b")
    await _seed_documents(
        database_a,
        ["Answer from model A"],
        [[0.5, 3**0.5 / 2, *([0.0] * (_EMBEDDING_DIM - 2))]],
    )
    await _seed_documents(
        database_b,
        ["First candidate from model B", "Second candidate from model B"],
        [[0.8, sign * 0.6, *([0.0] * (_EMBEDDING_DIM - 2))] for sign in (1, -1)],
    )
    knowledge_bases = [
        _kb_over(database_a, "space-a", embedding_model="test/model-a"),
        _kb_over(database_b, "space-b", embedding_model="test/model-b"),
    ]
    for kb in knowledge_bases:
        kb._embedder = _DeterministicEmbedder([1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))])
    params = SearchParams(query="answer", top_k=2, search_type="semantic")
    ranked = await search_knowledge_bases(knowledge_bases, replace(params, enable_mmr=False), limit=2)
    selected = await search_knowledge_bases(knowledge_bases, params, limit=2)

    assert {document.content for document in ranked.documents} == {
        "Answer from model A",
        "First candidate from model B",
    }
    assert [document.id for document in selected.documents] == [document.id for document in ranked.documents]
    for selected_doc, ranked_doc in zip(selected.documents, ranked.documents, strict=True):
        assert selected_doc.metadata["semantic_score"] == ranked_doc.metadata["semantic_score"]
        assert selected_doc.metadata["rrf_score"] == ranked_doc.metadata["rrf_score"]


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
@pytest.mark.parametrize("search_type", ["keyword", "hybrid"])
async def test_live_multi_kb_rrf_preserves_distinct_stored_sources_and_request_k(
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

    # The two identical chunks hold ranks 1 and 2 of every ranked list; rrf_k=1 scores them 1/2 and 1/3.
    assert [result["score"] for result in response["results"]] == pytest.approx([1 / 2, 1 / 3])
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

    results = await _search(
        kb,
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
        await _search(
            kb,
            "rerank contract",
            params=SearchParams(top_k=1, search_type="keyword", rerank=True, enable_mmr=False),
        )
    with pytest.raises(SearchError, match="rerank=True requested"):
        await _search(
            kb,
            "no matching document",
            params=SearchParams(top_k=1, search_type="keyword", rerank=True, enable_mmr=False),
        )


@pytest.mark.asyncio
async def test_live_mmr_failure_is_not_replaced_with_unranked_results(
    processing_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = await _fresh_database(processing_tenant)
    query_embedding = [1.0, 0.0, *([0.0] * (_EMBEDDING_DIM - 2))]
    await _seed_document(
        database,
        document_id="mmr-failure",
        contents=["semantic failure target"],
    )
    kb = make_knowledge_base(name="live-mmr-failure", description="test", source_paths=[], tenant="tenant-a")
    kb._vector_db = database
    kb._embedder = _DeterministicEmbedder(query_embedding)
    kb._initialized = True

    async def unavailable_embeddings(_ids: list[str]) -> dict[str, list[float]]:
        raise RuntimeError("stored embedding service unavailable")

    monkeypatch.setattr(multi_kb_search, "fetch_chunk_embeddings", unavailable_embeddings)

    with pytest.raises(RuntimeError, match="stored embedding service unavailable"):
        await _search(
            kb,
            "semantic failure",
            params=SearchParams(
                top_k=1,
                search_type="semantic",
                similarity_threshold=0.0,
                enable_mmr=True,
            ),
        )


@pytest.mark.asyncio
async def test_live_neighbor_failure_is_not_replaced_with_unexpanded_results(
    processing_tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = await _fresh_database(processing_tenant)
    await _seed_document(
        database,
        document_id="neighbor-failure",
        contents=["neighbor failure target", "neighbor failure context"],
    )
    kb = make_knowledge_base(name="live-neighbor-failure", description="test", source_paths=[], tenant="tenant-a")
    kb._vector_db = database
    kb._initialized = True

    async def unavailable_neighbors(_requests):
        raise RuntimeError("neighbor storage unavailable")

    monkeypatch.setattr(multi_kb_search, "fetch_neighbor_chunks_across_kbs", unavailable_neighbors)

    with pytest.raises(RuntimeError, match="neighbor storage unavailable"):
        await _search(
            kb,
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

    results = await _search(
        kb,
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

    results = await _search(
        kb,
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
@pytest.mark.parametrize("stored_neighbors", [False, True])
@pytest.mark.parametrize("rerank", [False, True])
async def test_live_multi_kb_neighbors_attach_only_to_fused_winners(
    processing_tenant, monkeypatch: pytest.MonkeyPatch, stored_neighbors: bool, rerank: bool
) -> None:
    """Expansion keeps interleaved winners in final order, including a rerank that reverses their scores."""
    database_a = await _fresh_database(processing_tenant)
    database_b = await _fresh_database(processing_tenant)
    strengths = {"doc-a": 4, "doc-b": 3, "doc-c": 2, "doc-d": 1}
    for database, names in ((database_a, ("doc-a", "doc-c")), (database_b, ("doc-b", "doc-d"))):
        if stored_neighbors:
            await _seed_windowed_documents(database, {name: strengths[name] for name in names})
        else:
            for name in names:
                await _seed_document(
                    database, document_id=name, contents=[" ".join(["target"] * strengths[name]) + f" answer in {name}"]
                )
    settings = {"reranker_model": "test/deterministic-reranker"} if rerank else {}
    knowledge_bases = [_kb_over(database_a, "fused-a", **settings), _kb_over(database_b, "fused-b", **settings)]
    if rerank:
        for kb in knowledge_bases:
            kb._reranker = _ReverseReranker()

    params = SearchParams(query="target", top_k=3, search_type="keyword", rerank=rerank, enable_mmr=False)
    ranked = await search_multiple_kbs(knowledge_bases=knowledge_bases, params=params, limit=3)
    winners = ["doc-d", "doc-c", "doc-b"] if rerank else ["doc-a", "doc-b", "doc-c"]
    assert [result["chunk"]["content"] for result in ranked["results"]] == [
        " ".join(["target"] * strengths[name]) + f" answer in {name}" for name in winners
    ]
    scores = [result["score"] for result in ranked["results"]]
    assert scores == sorted(scores, reverse=not rerank)

    fetch = pgvector_db.fetch_neighbor_chunks_across_kbs
    fetched_windows = []

    async def counted_fetch(requests):
        fetched_windows.append(requests)
        return await fetch(requests)

    monkeypatch.setattr(multi_kb_search, "fetch_neighbor_chunks_across_kbs", counted_fetch)
    expanded = await search_multiple_kbs(
        knowledge_bases=knowledge_bases, params=replace(params, neighboring_chunks_count=1), limit=3
    )

    assert len(fetched_windows) == 1
    assert len(fetched_windows[0]) == 3
    chunks = [result["chunk"] for result in expanded["results"]]
    primaries = [result for result in expanded["results"] if not result["chunk"]["metadata"].get("is_context_chunk")]
    assert [result["chunk"]["id"] for result in primaries] == [result["chunk"]["id"] for result in ranked["results"]]
    for primary, original in zip(primaries, ranked["results"], strict=True):
        assert primary["score"] == original["score"]
        for field in ("id", "content", "kb_id", "document_id", "source", "citation_id", "rrf_score"):
            assert primary["chunk"][field] == original["chunk"][field]
    neighbors = {chunk["content"] for chunk in chunks if chunk["metadata"].get("is_context_chunk")}
    expected_neighbors = (
        {f"{edge} of {name}" for name in winners for edge in ("opening", "closing")} if stored_neighbors else set()
    )
    assert neighbors == expected_neighbors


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

    ranked = await _search(kb, "target", params=params(0))
    expanded = await _search(kb, "target", params=params(1))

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
    # Each result keeps its real fused score; the reranker decides only the order.
    scores = [result["score"] for result in response["results"]]
    assert scores[0] < scores[1] < scores[2]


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
