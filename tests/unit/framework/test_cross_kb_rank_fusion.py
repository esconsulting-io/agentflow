"""Behavioral tests for cross-KB rank fusion (RRF).

These cover the exact correctness gaps the fusion rewrite fixes:

1. A chunk ingested into two KBs (same document_id+chunk_index) must appear
   exactly once in the fused output, with provenance from both KBs.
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
from framework.knowledge.mixins.result_fusion import ReciprocalRankFusion, fuse_cross_kb_results
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams

pytestmark = [pytest.mark.unit]

RRF_K = ReciprocalRankFusion().k


def _doc(*, doc_id: str, chunk_index: int, content: str, **extra_meta: Any) -> Document:
    """A search-result Document with canonical chunk-identity metadata."""
    metadata: dict[str, Any] = {
        "document_id": doc_id,
        "chunk_index": chunk_index,
        "score": extra_meta.pop("score", 0.0),
    }
    metadata.update(extra_meta)
    return Document(content=content, metadata=metadata)


def test_identical_chunk_in_two_kbs_appears_once_with_both_provenance() -> None:
    """Same document_id+chunk_index from 2 KBs → one fused entry, both KBs."""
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


class _OrderedFakeKB:
    """A KB whose ``search`` returns a fixed, already-final-ordered list.

    Mirrors the real contract: ``KnowledgeBase.search`` returns documents in
    final post-rerank/post-MMR order. No ``source_type`` so the website-refresh
    guard treats it as a non-website KB.
    """

    def __init__(self, name: str, ordered_docs: list[Document]) -> None:
        self.id = f"id_{name}"
        self.name = name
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


def test_rank_fusion_ignores_incommensurate_raw_scores() -> None:
    """Per-KB RANK decides cross-KB order, not raw cosine vs ts_rank scales.

    kb_semantic: a strong semantic hit, cosine ``semantic_score`` = 0.82,
                 ranked #1 in its KB.
    kb_keyword:  a marginal keyword-only hit, raw ``ts_rank_score`` = 7.4
                 (ts_rank_cd is unbounded and routinely >> cosine), but it is
                 only rank #2 in its own KB behind a better keyword hit.

    Old behavior: ``_extract_cross_kb_score`` compared 7.4 vs 0.82 and the
    marginal keyword chunk won. New behavior: RRF uses per-KB rank, so the
    rank-1 semantic hit (1/(k+1)) outranks the rank-2 keyword hit (1/(k+2)).
    """
    sem_top = _doc(doc_id="sem", chunk_index=0, content="strong semantic answer", semantic_score=0.82, score=0.82)
    kw_better = _doc(doc_id="kw", chunk_index=0, content="best keyword hit", ts_rank_score=9.1, score=9.1)
    kw_marginal = _doc(doc_id="kw", chunk_index=1, content="marginal keyword hit", ts_rank_score=7.4, score=7.4)

    fused = fuse_cross_kb_results([("kb_semantic", [sem_top]), ("kb_keyword", [kw_better, kw_marginal])])

    order = [(d.metadata["document_id"], d.metadata["chunk_index"]) for d in fused]
    # Rank-1 of each KB tie at 1/(k+1); deterministic tie-break by dedup key
    # ("docid::kw::0" < "docid::sem::0"), then the rank-2 keyword chunk last.
    assert order == [("kw", 0), ("sem", 0), ("kw", 1)]

    rrf_by_key = {(d.metadata["document_id"], d.metadata["chunk_index"]): d.metadata["rrf_score"] for d in fused}
    assert rrf_by_key[("sem", 0)] == pytest.approx(1.0 / (RRF_K + 1))
    assert rrf_by_key[("kw", 1)] == pytest.approx(1.0 / (RRF_K + 2))
    # The strong semantic hit (rank 1) strictly beats the marginal keyword hit
    # (rank 2) despite 0.82 << 7.4 — raw scores did NOT decide the order.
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
    # "docid::a::0" < "docid::b::0" < "docid::c::0". Then rank-2 of a/b tie at
    # 1/(k+2): "docid::a::1" < "docid::b::1".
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
