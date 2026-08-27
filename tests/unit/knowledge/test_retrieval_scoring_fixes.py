"""Regression tests for retrieval scoring/search correctness.

Covers three independent invariants that previously broke:

* Freshness decay must NOT gate the relevance threshold — an aged-but-relevant
  doc whose undecayed similarity clears ``threshold`` must survive, even though
  decay (always ≤ 1) drags its score below ``threshold``.
* MMR must not let a missing-embedding doc (0.0 sentinel) outrank a genuinely
  scored doc whose MMR score goes negative under low lambda.
* The in-memory metadata matcher and the SQL push-down filter must select the
  same chunks for the same filter dict (exact-equality for scalars).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from framework.knowledge.base import Document
from framework.knowledge.mixins.hybrid_search import HybridSearchMixin
from framework.knowledge.mixins.metadata_filtering import _value_matches
from framework.knowledge.mixins.result_fusion import apply_maximal_marginal_relevance
from framework.knowledge.mixins.scoring import apply_freshness_boost
from framework.knowledge.search_config import _create_fallback_config, validate_search_config

pytestmark = [pytest.mark.unit]


def _doc(doc_id: str, **metadata) -> Document:
    return Document(id=doc_id, content=f"content-{doc_id}", metadata=metadata)


def test_default_semantic_threshold_uses_calibrated_branch_local_cutoff():
    config = validate_search_config({"similarity_threshold": None})

    assert config["similarity_threshold"] == 0.45


def test_missing_yaml_fallback_uses_same_calibrated_semantic_cutoff():
    assert _create_fallback_config().global_defaults["similarity_threshold"] == 0.45


def test_explicit_semantic_threshold_is_not_rewritten():
    config = validate_search_config({"similarity_threshold": 0.38})

    assert config["similarity_threshold"] == 0.38


def test_neighboring_chunk_limit_rejects_invalid_values():
    with pytest.raises(ValueError, match="context_window must be between 0 and 10"):
        validate_search_config({"context_window": 11})


# ---------------------------------------------------------------------------
# BUG #15 — freshness decay must not gate the relevance threshold
# ---------------------------------------------------------------------------


def test_freshness_decay_pushes_relevant_doc_below_raw_threshold():
    """An aged doc's decayed score can fall under a threshold its raw score clears.

    This is the precondition for the bug: if the gate ran on the decayed score,
    the doc would be dropped. The search layer must gate on the *undecayed*
    score, so this test pins the decay behaviour that makes that necessary.
    """
    old_date = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    raw_score = 0.80
    threshold = 0.75

    [(doc, decayed)] = apply_freshness_boost([(_doc("a", modified_date=old_date), raw_score)], half_life_days=30.0)

    assert decayed < threshold < raw_score, "decay should drag an aged-but-relevant doc under the threshold"
    assert doc.id == "a"


class _StubHybridSearch(HybridSearchMixin):
    """Concrete mixin with stubbed branches to test gate/decay ordering."""

    def __init__(
        self,
        semantic: list[tuple[Document, float]],
        keyword: list[tuple[Document, float]] | None = None,
    ):
        super().__init__()
        self._semantic = semantic
        self._keyword = keyword or []

    async def _semantic_search(self, query_embedding, top_k, metadata_filters=None, **kwargs):
        return list(self._semantic)

    async def _keyword_search(self, query, top_k, metadata_filters=None):
        return list(self._keyword)

    async def fetch_document_by_id(self, doc_id):
        return None


@pytest.mark.asyncio
async def test_semantic_threshold_gates_undecayed_score_not_decayed():
    """An aged doc whose undecayed similarity clears the threshold must survive
    semantic search even though freshness decay drags its score below it."""
    old_date = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    fresh_date = datetime.now(timezone.utc).isoformat()

    # ``aged`` clears the 0.75 threshold on raw similarity (0.80) but decays
    # below it; ``below`` never clears the threshold and must be dropped.
    aged = _doc("aged", modified_date=old_date)
    fresh = _doc("fresh", modified_date=fresh_date)
    below = _doc("below", modified_date=fresh_date)
    db = _StubHybridSearch([(aged, 0.80), (fresh, 0.78), (below, 0.50)])

    results = await db.hybrid_search(
        query_embedding=[1.0, 0.0],
        query="q",
        top_k=10,
        threshold=0.75,
        search_type="semantic",
        freshness_boost=True,
        freshness_half_life_days=30.0,
    )

    ids = {d.id for d, _ in results}
    assert "aged" in ids, "aged-but-relevant doc must survive — decay must not gate the threshold"
    assert "fresh" in ids
    assert "below" not in ids, "sub-threshold doc must be dropped on undecayed score"


@pytest.mark.asyncio
async def test_hybrid_semantic_threshold_does_not_exclude_lexical_only_match():
    lexical = _doc("lexical")
    unrelated_semantic = _doc("semantic")
    db = _StubHybridSearch([(unrelated_semantic, 0.50)], [(lexical, 0.07)])

    results = await db.hybrid_search(
        query_embedding=[1.0, 0.0],
        query="exact policy phrase",
        top_k=10,
        threshold=0.75,
        search_type="hybrid",
    )

    assert [document.id for document, _score in results] == ["lexical"]


def test_freshness_only_reorders_recent_above_old():
    """Decay must preserve relevance ranking within a freshness tie, favouring recent docs."""
    now = datetime.now(timezone.utc)
    recent = (now - timedelta(days=1)).isoformat()
    old = (now - timedelta(days=400)).isoformat()

    boosted = apply_freshness_boost(
        [(_doc("recent", modified_date=recent), 0.6), (_doc("old", modified_date=old), 0.6)],
        half_life_days=30.0,
    )
    boosted.sort(key=lambda x: -x[1])
    assert [d.id for d, _ in boosted] == ["recent", "old"]


# ---------------------------------------------------------------------------
# RUNNER-UP R2 — missing-embedding doc must not win MMR selection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mmr_does_not_select_unembedded_doc_over_relevant_one():
    """With low lambda a real doc's MMR score goes negative; the 0.0 sentinel
    of an un-embeddable doc must NOT outrank it."""
    query_embedding = [1.0, 0.0]

    # Two genuinely relevant docs (embeddings aligned with the query) and one
    # un-embeddable doc. Under low lambda the second selected real doc gets a
    # negative MMR score (diversity penalty dominates).
    relevant_a = _doc("rel_a", embedding=[1.0, 0.0])
    relevant_b = _doc("rel_b", embedding=[0.99, 0.14])
    no_embedding = _doc("no_emb")  # no 'embedding' key

    results = [(relevant_a, 0.9), (relevant_b, 0.8), (no_embedding, 0.7)]

    class _Embedder:  # presence enables the MMR path; never invoked here
        pass

    mmr_results = await apply_maximal_marginal_relevance(
        results,
        query_embedding,
        lambda_param=0.1,  # diversity-heavy → real docs can go negative
        top_k=3,
        embedder=_Embedder(),
    )

    selected_ids = [doc.id for doc, _ in mmr_results]
    # Both genuinely-scored docs must be selected before the un-embeddable one.
    assert selected_ids[:2] == ["rel_a", "rel_b"]
    assert selected_ids[2] == "no_emb"


@pytest.mark.asyncio
async def test_mmr_top_k_excludes_unembedded_when_enough_real_docs():
    """When top_k is satisfied by scored docs, the un-embeddable doc is dropped."""
    query_embedding = [1.0, 0.0]
    results = [
        (_doc("rel_a", embedding=[1.0, 0.0]), 0.9),
        (_doc("rel_b", embedding=[0.9, 0.4]), 0.8),
        (_doc("no_emb"), 0.7),
    ]

    class _Embedder:
        pass

    mmr_results = await apply_maximal_marginal_relevance(
        results, query_embedding, lambda_param=0.1, top_k=2, embedder=_Embedder()
    )

    selected_ids = [doc.id for doc, _ in mmr_results]
    assert selected_ids == ["rel_a", "rel_b"]
    assert "no_emb" not in selected_ids


# ---------------------------------------------------------------------------
# RUNNER-UP R3 — in-memory matcher must agree with the SQL exact-equality path
# ---------------------------------------------------------------------------


def test_scalar_string_match_is_exact_not_substring():
    """``{field: "Support"}`` must NOT match ``"Support Tier 2"`` (SQL uses ``=``)."""
    assert _value_matches("Support", "Support") is True
    assert _value_matches("Support Tier 2", "Support") is False
    assert _value_matches("support", "Support") is False  # case-sensitive, like SQL text


def test_scalar_match_parity_with_sql_compiler():
    """The in-memory scalar match and the SQL push-down must agree per filter.

    The SQL path compiles ``{field: value}`` to an exact-equality expression
    over both current flat metadata and legacy nested custom metadata. The
    in-memory matcher must select exactly the rows that bind would match.
    """
    from framework.knowledge.vectordb.pgvector_db import PGVectorDB

    db = PGVectorDB(table_name="kb_test", dsn="postgres://fake/db", kb_id="kb-1")
    where, params = db._compile_filters({"category": "Support"})
    assert "COALESCE(chunk_metadata->'custom'->> 'category', chunk_metadata->> 'category')" in where
    assert where.endswith(" = $1::text")
    assert params == ["Support"]

    # Rows the SQL ``=`` bind would (not) match, mirrored by the in-memory path.
    assert _value_matches("Support", params[0]) is True
    assert _value_matches("Support Tier 2", params[0]) is False
    assert _value_matches("Customer Support", params[0]) is False
