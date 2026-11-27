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
from framework.knowledge.mixins.result_fusion import maximal_marginal_relevance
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


def test_mmr_does_not_select_unembedded_doc_over_relevant_one():
    """With low lambda a real doc's MMR score goes negative; a doc without a stored vector must NOT outrank it."""
    results = [(_doc("rel_a"), 0.9), (_doc("rel_b"), 0.8), (_doc("no_emb"), 0.7)]
    embeddings = {"rel_a": [1.0, 0.0], "rel_b": [0.99, 0.14]}

    selected = maximal_marginal_relevance(
        results, embeddings, dict.fromkeys(embeddings, "model"), lambda_param=0.1, top_k=3
    )

    assert [doc.id for doc in selected] == ["rel_a", "rel_b", "no_emb"]


def test_mmr_top_k_excludes_unembedded_when_enough_real_docs():
    """When top_k is satisfied by scored docs, the un-embeddable doc is dropped."""
    results = [(_doc("rel_a"), 0.9), (_doc("rel_b"), 0.8), (_doc("no_emb"), 0.7)]
    embeddings = {"rel_a": [1.0, 0.0], "rel_b": [0.9, 0.4]}

    selected = maximal_marginal_relevance(
        results, embeddings, dict.fromkeys(embeddings, "model"), lambda_param=0.1, top_k=2
    )

    assert [doc.id for doc in selected] == ["rel_a", "rel_b"]


def test_mmr_measures_redundancy_only_within_one_embedding_space():
    """Stored vectors of different embedding models are not comparable, so they never penalize each other."""
    results = [(_doc("a1"), 0.9), (_doc("a2"), 0.85), (_doc("b1"), 0.5)]
    embeddings = {"a1": [1.0, 0.0], "a2": [1.0, 0.0], "b1": [1.0, 0.0]}
    spaces = {"a1": "model-a", "a2": "model-a", "b1": "model-b"}

    selected = maximal_marginal_relevance(results, embeddings, spaces, lambda_param=0.5, top_k=2)

    assert [doc.id for doc in selected] == ["a1", "b1"]
