"""Surrounding-chunk expansion runs at the FINAL result stage only.

Fail-on-baseline: expansion used to run inside the vector-DB hybrid/semantic
path — after the per-search top_k cut but BEFORE multi-query and cross-KB
fusion — so neighbor chunks entered fusion as ranked hits and inflated the
candidate lists. Neighbors must now be attached only to the surviving final
winners (post-fusion/rerank/MMR), marked ``is_context_chunk``.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = [pytest.mark.unit]


class _FakeNeighborVectorDB:
    """Vector DB stub: ranked hits + batched neighbor fetch."""

    def __init__(self, hits: list[tuple[Document, float]]) -> None:
        self.hits = hits
        self.search_kwargs: list[dict[str, Any]] = []
        self.neighbor_requests: list[tuple[str, int, int]] = []

    async def search(
        self,
        *,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str,
        search_type: str = "hybrid",
        metadata_filters: dict | None = None,
        alpha: float | None = None,
        rrf_k: int | None = None,
        freshness_boost: bool | None = None,
        freshness_half_life_days: float | None = None,
        title_alpha: float | None = None,
        field_alphas: dict[str, float] | None = None,
        denied_resource_ids: list[str] | None = None,
    ) -> list[tuple[Document, float]]:
        self.search_kwargs.append({"top_k": top_k, "search_type": search_type})
        return self.hits[:top_k]

    async def fetch_neighbor_chunks_batch(self, requests: list[tuple[str, int, int]]) -> dict[str, list[Document]]:
        self.neighbor_requests.extend(requests)
        results: dict[str, list[Document]] = {}
        for document_id, center, _window in requests:
            results[document_id] = [
                Document(
                    id=f"{document_id}_c{idx}",
                    content=f"{document_id} chunk {idx}",
                    metadata={"document_id": document_id, "chunk_index": idx},
                )
                for idx in (center - 1, center, center + 1)
                if idx >= 0
            ]
        return results


def _hit(document_id: str, score: float) -> tuple[Document, float]:
    return (
        Document(
            id=f"{document_id}_c1",
            content=f"{document_id} primary",
            metadata={"document_id": document_id, "chunk_index": 1, "score": score},
        ),
        score,
    )


def _make_kb(hits: list[tuple[Document, float]]) -> tuple[KnowledgeBase, _FakeNeighborVectorDB]:
    kb = make_knowledge_base(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._initialized = True
    vector_db = _FakeNeighborVectorDB(hits)
    kb._vector_db = vector_db  # type: ignore[assignment]

    class _FakeEmbedder:
        async def prepare_model(self, tenant_id: str) -> str:
            return kb.embedding_model

        async def embed_queries(self, queries: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in queries]

        async def embed_query(self, query: str) -> list[float]:
            return [1.0, 0.0]

    kb._embedder = _FakeEmbedder()  # type: ignore[assignment]
    return kb, vector_db


@pytest.mark.asyncio
@pytest.mark.parametrize("rerank", [False, True])
async def test_single_kb_expansion_attaches_neighbors_to_final_winners_only(rerank: bool) -> None:
    hits = [_hit("docA", 0.9), _hit("docB", 0.8), _hit("docC", 0.7)]
    kb, vector_db = _make_kb(hits)

    if rerank:

        class _ReversingReranker:
            async def rerank(self, query: str, documents: list[Document], top_n: int) -> list[Document]:
                # The provider promotes B while the fused scores still favor A.
                return [documents[1], documents[0], *documents[2:]][:top_n]

        kb.reranker_model = "cohere/rerank-v4.0-fast"
        kb._reranker = _ReversingReranker()  # type: ignore[assignment]

    params = SearchParams(
        query="q",
        top_k=2,
        search_type="hybrid",
        neighboring_chunks_count=1,
    )
    results = await kb.search("q", params=params)

    # The vector DB is never asked to expand — no context_window kwarg exists
    # on its search signature and only ranked hits are returned.
    assert vector_db.search_kwargs, "vector search was not executed"

    primaries = [doc for doc in results if not doc.metadata.get("is_context_chunk")]
    neighbors = [doc for doc in results if doc.metadata.get("is_context_chunk")]

    assert len(primaries) == 2, f"top_k winners must be exactly 2, got {[d.id for d in primaries]}"
    assert [doc.metadata["document_id"] for doc in primaries] == (["docB", "docA"] if rerank else ["docA", "docB"])
    assert neighbors, "neighbors must be attached to the final winners"
    # Neighbors belong ONLY to winners — the cut docC never gets expanded.
    assert {doc.metadata["document_id"] for doc in neighbors} == {"docA", "docB"}
    assert {req[0] for req in vector_db.neighbor_requests} == {"docA", "docB"}
    assert len(results) > 2, "attached neighbors extend the list beyond top_k"


class _FakeSearchOnlyKB:
    """Multi-KB stand-in that records the params its search receives."""

    def __init__(self, name: str, hits: list[Document]) -> None:
        self.id = f"id-{name}"
        self.name = name
        self.source_type = "file"
        self._initialized = True
        self.hits = hits
        self.received_params: list[SearchParams] = []
        self.vector_db = _FakeNeighborVectorDB([])
        self.vector_db.kb_id = self.id  # type: ignore[attr-defined]

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, *, query: str, params: SearchParams) -> list[Document]:
        self.received_params.append(params)
        return self.hits[: params.top_k]


def _kb_doc(document_id: str, score: float) -> Document:
    return Document(
        id=f"{document_id}_c1",
        content=f"{document_id} primary",
        metadata={"document_id": document_id, "chunk_index": 1, "score": score},
    )


def _fetch_neighbours_across_fake_kbs(knowledge_bases: list[Any]):
    """The cross-KB batch fetch over the fake vector DBs (the SQL itself is covered by the integration tests)."""
    vector_dbs = {kb.vector_db.kb_id: kb.vector_db for kb in knowledge_bases}

    async def fetch(requests: list[tuple[str, str, int, int]]) -> dict[tuple[str, str], list[Document]]:
        fetched: dict[tuple[str, str], list[Document]] = {}
        for kb_id, document_id, center, window in requests:
            by_document = await vector_dbs[kb_id].fetch_neighbor_chunks_batch([(document_id, center, window)])
            fetched[(kb_id, document_id)] = by_document[document_id]
        return fetched

    return fetch


@pytest.mark.asyncio
async def test_multi_kb_expansion_runs_after_cross_kb_fusion(monkeypatch: pytest.MonkeyPatch) -> None:
    kb_a = _FakeSearchOnlyKB("alpha", [_kb_doc("docA", 0.9), _kb_doc("docB", 0.8), _kb_doc("docC", 0.7)])
    kb_b = _FakeSearchOnlyKB("beta", [_kb_doc("docD", 0.85)])
    monkeypatch.setattr(
        "framework.knowledge.vectordb.pgvector_db.fetch_neighbor_chunks_across_kbs",
        _fetch_neighbours_across_fake_kbs([kb_a, kb_b]),
    )

    params = SearchParams(query="q", top_k=2, neighboring_chunks_count=1)
    result = await search_multiple_kbs(knowledge_bases=[kb_a, kb_b], params=params, limit=2)

    # Per-KB searches must NOT expand — neighbors would otherwise enter
    # cross-KB fusion as ranked hits (the baseline bug).
    for kb in (kb_a, kb_b):
        received = kb.received_params[0]
        assert received.enable_surrounding_chunks is False
        assert received.neighboring_chunks_count == 0

    chunks = [item["chunk"] for item in result["results"]]
    primaries = [c for c in chunks if not c["metadata"].get("is_context_chunk")]
    neighbors = [c for c in chunks if c["metadata"].get("is_context_chunk")]

    # Fusion ranking decided the winners (docA rank1+docD rank1 beat the tail);
    # only those two fused winners were expanded.
    assert len(primaries) == 2
    winner_ids = {c["metadata"]["document_id"] for c in primaries}
    assert winner_ids == {"docA", "docD"}
    assert neighbors, "fused winners must carry their surrounding chunks"
    assert {c["metadata"]["document_id"] for c in neighbors} == winner_ids
    assert result["total_results"] > 2, "neighbors extend the list beyond the limit"


@pytest.mark.asyncio
async def test_adjacent_winners_both_stay_primary_with_original_metadata() -> None:
    """Two final winners inside each other's context window both stay primaries.

    Fail-on-baseline: ``expand_context_window`` re-emits every chunk as a
    rebuilt copy of the fetched row, so the lower-ranked winner surfaced only
    as its higher-ranked sibling's neighbor — demoted to ``is_context_chunk``
    with a distance-decayed score, and stripped of the pipeline metadata its
    final-stage Document carried (``rrf_score``, ``fusion_sources``, ...).
    """
    from framework.knowledge.mixins.context_expansion import expand_final_results

    winners = [
        Document(
            id="docA_c1",
            content="docA chunk 1",
            metadata={
                "document_id": "docA",
                "chunk_index": 1,
                "score": 0.9,
                "rrf_score": 0.9,
                "fusion_sources": ["alpha"],
            },
        ),
        Document(
            id="docA_c2",
            content="docA chunk 2",
            metadata={
                "document_id": "docA",
                "chunk_index": 2,
                "score": 0.8,
                "rrf_score": 0.8,
                "fusion_sources": ["alpha"],
            },
        ),
    ]

    class _AdjacentFetcher:
        async def fetch_neighbor_chunks_batch(self, requests: list[tuple[str, int, int]]) -> dict[str, list[Document]]:
            return {
                "docA": [
                    Document(
                        id=f"docA_c{idx}",
                        content=f"docA chunk {idx}",
                        metadata={"document_id": "docA", "chunk_index": idx},
                    )
                    for idx in range(4)
                ]
            }

    results = await expand_final_results(winners, 1, _AdjacentFetcher())  # type: ignore[arg-type]

    by_id = {doc.id: doc for doc in results}
    for winner in winners:
        emitted = by_id[winner.id]
        assert not emitted.metadata.get("is_context_chunk"), f"winner {winner.id} was demoted to a context chunk"
        assert emitted.metadata["score"] == winner.metadata["score"], f"winner {winner.id} lost its ranked score"
        assert emitted.metadata["rrf_score"] == winner.metadata["rrf_score"]
        assert emitted.metadata["fusion_sources"] == ["alpha"]
    # True neighbors (c0, c3) are context chunks with decayed scores.
    neighbors = [doc for doc in results if doc.metadata.get("is_context_chunk")]
    assert {doc.id for doc in neighbors} == {"docA_c0", "docA_c3"}
    assert all(doc.metadata["score"] < 0.8 for doc in neighbors)
