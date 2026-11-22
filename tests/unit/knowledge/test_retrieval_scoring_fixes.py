"""Regression tests for retrieval scoring configuration and MMR selection.

* The default semantic threshold is the calibrated cutoff.
* MMR must not let a missing-embedding doc (0.0 sentinel) outrank a genuinely
  scored doc whose MMR score goes negative under low lambda.

Threshold gating and freshness decay run through real PostgreSQL in
``tests/integration/knowledge/test_pgvector_search_correctness.py``.
"""

from __future__ import annotations

import pytest

from framework.knowledge.base import Document
from framework.knowledge.mixins.result_fusion import apply_maximal_marginal_relevance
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

    mmr_results = await apply_maximal_marginal_relevance(
        results,
        query_embedding,
        lambda_param=0.1,  # diversity-heavy → real docs can go negative
        top_k=3,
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

    mmr_results = await apply_maximal_marginal_relevance(results, query_embedding, lambda_param=0.1, top_k=2)

    selected_ids = [doc.id for doc, _ in mmr_results]
    assert selected_ids == ["rel_a", "rel_b"]
    assert "no_emb" not in selected_ids
