"""Behavioral tests for cross-KB rank fusion (RRF).

These cover the exact correctness gaps the fusion rewrite fixes:

1. Distinct stored chunks remain separate evidence even when their text or
   document metadata matches. Repeated hits for one stored chunk fuse once.
2. A single KB routed through ``search_multiple_kbs`` must keep that KB's
   post-MMR/post-rerank order — fusion must not re-sort it away.
3. Cross-KB ordering is decided by per-KB RANK, not by incommensurate raw
   relevance scores: a marginal keyword-only hit with a large ``ts_rank_score``
   must not outrank a strong semantic hit just because its raw score is bigger.
4. Multiple KBs interleave by RRF, with a deterministic tie-break.

The fusion math (``fuse_cross_kb_results``) is exercised directly. The single-KB
ordering test drives the real ``search_multiple_kbs`` so the plumbing that
carries per-KB order into the fusion input is also covered; the fake KB only
stands in for KB I/O, the ranking/fusion code under test is the real code.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge.base import Document
from framework.knowledge.mixins.result_fusion import (
    ReciprocalRankFusion,
    fuse_cross_kb_results,
    fuse_multi_query_results,
)
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.unit]

RRF_K = ReciprocalRankFusion().k


def _doc(*, doc_id: str, chunk_index: int, content: str, **extra_meta: Any) -> Document:
    """Repeated fixtures for one stored chunk share its explicit row ID."""
    metadata: dict[str, Any] = {
        "document_id": doc_id,
        "chunk_index": chunk_index,
        "score": extra_meta.pop("score", 0.0),
    }
    metadata.update(extra_meta)
    return Document(id=f"{doc_id}:{chunk_index}", content=content, metadata=metadata)


def test_same_stored_chunk_in_two_result_lists_fuses_with_both_provenance() -> None:
    """Repeated hits for the exact same stored row combine their ranks."""
    shared_a = _doc(doc_id="handbook", chunk_index=3, content="PTO policy text")
    shared_b = _doc(doc_id="handbook", chunk_index=3, content="PTO policy text")
    only_a = _doc(doc_id="handbook", chunk_index=7, content="travel policy text")

    fused = fuse_cross_kb_results([("kb_hr", [shared_a, only_a]), ("kb_legal", [shared_b])])

    keys = [(d.metadata["document_id"], d.metadata["chunk_index"]) for d in fused]
    assert keys.count(("handbook", 3)) == 1, f"shared chunk duplicated: {keys}"
    assert len(fused) == 2

    shared = next(d for d in fused if d.metadata["chunk_index"] == 3)
    assert sorted(shared.metadata["fusion_sources"]) == ["kb_hr", "kb_legal"]

    # RRF sums across both KBs: shared chunk is rank 1 in kb_hr (1/(k+1)) and
    # rank 1 in kb_legal (1/(k+1)); only_a is rank 2 in kb_hr alone.
    expected_shared = 2.0 * (1.0 / (RRF_K + 1))
    expected_only_a = 1.0 / (RRF_K + 2)
    assert shared.metadata["rrf_score"] == pytest.approx(expected_shared)
    assert fused[0].metadata["chunk_index"] == 3
    assert fused[1].metadata["rrf_score"] == pytest.approx(expected_only_a)


@pytest.mark.parametrize("fusion", ["hybrid", "multi_query", "cross_kb"])
@pytest.mark.parametrize("same_text", [True, False])
@pytest.mark.parametrize("with_metadata", [True, False])
def test_distinct_stored_chunks_preserve_matching_source_evidence(
    fusion: str, same_text: bool, with_metadata: bool
) -> None:
    metadata = {"document_id": "policy", "chunk_index": 0} if with_metadata else {}
    first = Document(id="kb-a:source-a:0", content="Manager approval is required before transfer.", metadata=metadata)
    second = Document(
        id="kb-b:source-b:0",
        content=first.content if same_text else "Manager approval is required before any transfer.",
        metadata=metadata,
    )
    repeated = first.model_copy(deep=True)
    if fusion == "hybrid":
        results = ReciprocalRankFusion().fuse([(first, 0.9), (second, 0.8)], [(repeated, 0.7)])
        documents = [document for document, _score in results]
    elif fusion == "multi_query":
        results = fuse_multi_query_results(
            {"first": [(first, 0.9), (second, 0.8)], "second": [(repeated, 0.7)]}, k=RRF_K
        )
        documents = [document for document, _score in results]
    else:
        documents = fuse_cross_kb_results([("kb_a", [first, second]), ("kb_b", [repeated])])

    assert [document.id for document in documents] == [first.id, second.id]
    assert [document.content for document in documents] == [first.content, second.content]


def test_within_kb_rrf_deduplicates_by_stored_chunk_id() -> None:
    semantic = _doc(doc_id="policy", chunk_index=3, content="Canonical passage", semantic_score=0.88)
    lexical = _doc(doc_id="policy", chunk_index=3, content="Canonical passage", fts_rank=0.12)

    fused = ReciprocalRankFusion().fuse([(semantic, 0.88)], [(lexical, 0.12)])

    assert len(fused) == 1
    assert fused[0][0].metadata["fusion_sources"] == ["semantic", "keyword"]


def test_within_kb_rrf_counts_each_stored_chunk_once_per_branch() -> None:
    first = _doc(doc_id="policy", chunk_index=3, content="Canonical passage", semantic_score=0.88)
    duplicate = _doc(doc_id="policy", chunk_index=3, content="Canonical passage", semantic_score=0.86)
    distinct = _doc(doc_id="policy", chunk_index=4, content="Next passage", semantic_score=0.80)

    fused = ReciprocalRankFusion().fuse([(first, 0.88), (duplicate, 0.86), (distinct, 0.80)], [])

    assert len(fused) == 2
    assert fused[0][1] == pytest.approx(1.0 / (RRF_K + 1))
    assert fused[1][1] == pytest.approx(1.0 / (RRF_K + 2))
    assert fused[0][0].metadata["fusion_sources"] == ["semantic"]


def test_multi_query_rrf_counts_each_stored_chunk_once_per_query() -> None:
    first = _doc(doc_id="policy", chunk_index=3, content="Canonical passage")
    duplicate = _doc(doc_id="policy", chunk_index=3, content="Canonical passage")
    distinct = _doc(doc_id="policy", chunk_index=4, content="Next passage")

    fused = fuse_multi_query_results(
        {
            "first wording": [(first, 0.9), (duplicate, 0.8), (distinct, 0.7)],
            "second wording": [(first, 0.85)],
        },
        k=RRF_K,
    )

    assert len(fused) == 2
    scores = {(document.metadata["document_id"], document.metadata["chunk_index"]): score for document, score in fused}
    assert scores[("policy", 3)] == pytest.approx(2.0 * (1.0 / (RRF_K + 1)))
    assert scores[("policy", 4)] == pytest.approx(1.0 / (RRF_K + 2))


def test_cross_kb_rrf_counts_duplicate_chunk_once_per_kb() -> None:
    shared_a = _doc(doc_id="policy", chunk_index=3, content="Canonical passage")
    duplicate_a = _doc(doc_id="policy", chunk_index=3, content="Canonical passage")
    shared_b = _doc(doc_id="policy", chunk_index=3, content="Canonical passage")

    [fused] = fuse_cross_kb_results([("kb_a", [shared_a, duplicate_a]), ("kb_b", [shared_b])])

    assert fused.metadata["rrf_score"] == pytest.approx(2.0 * (1.0 / (RRF_K + 1)))
    assert fused.metadata["fusion_sources"] == ["kb_a", "kb_b"]


class _OrderedFakeKB:
    """A KB whose ``search`` returns a fixed, already-final-ordered list.

    Mirrors the real contract: ``KnowledgeBase.search`` returns documents in
    final post-rerank/post-MMR order. Source lifecycle state is intentionally
    irrelevant to this retrieval contract.
    """

    def __init__(self, name: str, ordered_docs: list[Document]) -> None:
        self.id = f"id_{name}"
        self.name = name
        self.source_type = "file"
        self._initialized = True
        self._ordered_docs = ordered_docs

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, **_kwargs: Any) -> list[Document]:
        return list(self._ordered_docs)


@pytest.mark.asyncio
async def test_single_kb_through_multi_search_preserves_post_mmr_order() -> None:
    """One KB via search_multiple_kbs → fused order == KB's returned order.

    The KB returns docs in an order that is the OPPOSITE of their raw ``score``
    (simulating MMR/rerank having reordered them). The old code re-sorted by
    raw score and would have flipped this; RRF on a single rank list is a
    strict order-preserving no-op.
    """
    # Returned order: strong→weak by intent, but raw scores ascending so a
    # score re-sort would reverse it.
    ranked = [
        _doc(doc_id="d", chunk_index=0, content="best (mmr/rerank #1)", score=0.10),
        _doc(doc_id="d", chunk_index=1, content="second", score=0.50),
        _doc(doc_id="d", chunk_index=2, content="third", score=0.90),
    ]
    kb = _OrderedFakeKB("solo", ranked)
    params = SearchParams(query="q", top_k=3)

    out = await search_multiple_kbs(knowledge_bases=[kb], params=params, limit=3)

    result_chunks = [r["chunk"]["chunk_index"] for r in out["results"]]
    assert result_chunks == [0, 1, 2], f"single-KB order not preserved (MMR/rerank discarded): {result_chunks}"
    # RRF score must be strictly decreasing with rank (monotonic no-op).
    scores = [r["score"] for r in out["results"]]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] > scores[1] > scores[2]


@pytest.mark.asyncio
async def test_result_limit_reports_truncation() -> None:
    documents = [
        _doc(doc_id="guide", chunk_index=index, content=f"section {index}", score=1.0 - index / 10)
        for index in range(6)
    ]

    out = await search_multiple_kbs(
        knowledge_bases=[_OrderedFakeKB("guide", documents)],
        params=SearchParams(query="q", top_k=5),
        limit=5,
    )

    assert len(out["results"]) == 5
    assert out["total_results"] == 5
    # 6 qualified candidates against a limit of 5: the budget cut the tail.
    assert out["search_metadata"]["truncated"] is True


@pytest.mark.asyncio
async def test_result_limit_does_not_force_fill_or_mark_single_match_truncated() -> None:
    only_match = _doc(doc_id="guide", chunk_index=0, content="only qualified section", score=0.9)

    out = await search_multiple_kbs(
        knowledge_bases=[_OrderedFakeKB("guide", [only_match])],
        params=SearchParams(query="q", top_k=5),
        limit=5,
    )

    assert len(out["results"]) == 1
    assert out["search_metadata"]["truncated"] is False


def test_rank_fusion_ignores_incommensurate_raw_scores() -> None:
    """Per-KB RANK decides cross-KB order, not raw cosine vs ts_rank scales.

    kb_semantic: a strong semantic hit, cosine ``semantic_score`` = 0.82,
                 ranked #1 in its KB.
    kb_keyword:  a marginal keyword-only hit, bounded ``ts_rank_score`` = 0.95,
                 but it is only rank #2 in its own KB behind a better keyword
                 hit. Both scores fit in [0, 1] but remain incommensurate.

    Old behavior: ``_extract_cross_kb_score`` compared 0.95 vs 0.82 and the
    marginal keyword chunk won. New behavior: RRF uses per-KB rank, so the
    rank-1 semantic hit (1/(k+1)) outranks the rank-2 keyword hit (1/(k+2)).
    """
    sem_top = _doc(doc_id="sem", chunk_index=0, content="strong semantic answer", semantic_score=0.82, score=0.82)
    kw_better = _doc(doc_id="kw", chunk_index=0, content="best keyword hit", ts_rank_score=0.99, score=0.99)
    kw_marginal = _doc(doc_id="kw", chunk_index=1, content="marginal keyword hit", ts_rank_score=0.95, score=0.95)

    fused = fuse_cross_kb_results([("kb_semantic", [sem_top]), ("kb_keyword", [kw_better, kw_marginal])])

    order = [(d.metadata["document_id"], d.metadata["chunk_index"]) for d in fused]
    # Rank-1 of each KB tie at 1/(k+1); deterministic tie-break by dedup key
    # ("kw:0" < "sem:0"), then the rank-2 keyword chunk last.
    assert order == [("kw", 0), ("sem", 0), ("kw", 1)]

    rrf_by_key = {(d.metadata["document_id"], d.metadata["chunk_index"]): d.metadata["rrf_score"] for d in fused}
    assert rrf_by_key[("sem", 0)] == pytest.approx(1.0 / (RRF_K + 1))
    assert rrf_by_key[("kw", 1)] == pytest.approx(1.0 / (RRF_K + 2))
    # The strong semantic hit (rank 1) strictly beats the marginal keyword hit
    # (rank 2) despite 0.82 < 0.95 — raw scores did NOT decide the order.
    assert rrf_by_key[("sem", 0)] > rrf_by_key[("kw", 1)]


def test_multi_kb_interleave_by_rrf_with_deterministic_tiebreak() -> None:
    """3 KBs interleave by RRF; equal-RRF entries tie-break deterministically."""
    kb_a = [
        _doc(doc_id="a", chunk_index=0, content="a0", score=0.99),
        _doc(doc_id="a", chunk_index=1, content="a1", score=0.40),
    ]
    kb_b = [
        _doc(doc_id="b", chunk_index=0, content="b0", score=0.10),
        _doc(doc_id="b", chunk_index=1, content="b1", score=0.05),
    ]
    kb_c = [
        _doc(doc_id="c", chunk_index=0, content="c0", score=0.70),
    ]

    fused = fuse_cross_kb_results([("kb_a", kb_a), ("kb_b", kb_b), ("kb_c", kb_c)])
    order = [(d.metadata["document_id"], d.metadata["chunk_index"]) for d in fused]

    # Rank-1 of every KB ties at 1/(k+1); tie-break by dedup key asc:
    # "a:0" < "b:0" < "c:0". Then rank-2 of a/b tie at
    # 1/(k+2): "a:1" < "b:1".
    assert order == [("a", 0), ("b", 0), ("c", 0), ("a", 1), ("b", 1)]

    scores = [d.metadata["rrf_score"] for d in fused]
    assert scores[0] == scores[1] == scores[2] == pytest.approx(1.0 / (RRF_K + 1))
    assert scores[3] == scores[4] == pytest.approx(1.0 / (RRF_K + 2))
    assert scores[2] > scores[3]

    # Re-running yields the identical order (determinism, no dict-order leak).
    again = fuse_cross_kb_results(
        [
            (
                "kb_a",
                [
                    _doc(doc_id="a", chunk_index=0, content="a0", score=0.99),
                    _doc(doc_id="a", chunk_index=1, content="a1", score=0.40),
                ],
            ),
            (
                "kb_b",
                [
                    _doc(doc_id="b", chunk_index=0, content="b0", score=0.10),
                    _doc(doc_id="b", chunk_index=1, content="b1", score=0.05),
                ],
            ),
            ("kb_c", [_doc(doc_id="c", chunk_index=0, content="c0", score=0.70)]),
        ]
    )
    assert [(d.metadata["document_id"], d.metadata["chunk_index"]) for d in again] == order
