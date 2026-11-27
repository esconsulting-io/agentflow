"""Reciprocal Rank Fusion of ranked lists, as knowledge-base search and memory recall use it.

The fusion function is pure and exercised directly. Search ordering, truncation and neighbour expansion run on
real PostgreSQL in ``tests/integration/knowledge_integration/test_retrieval_pipeline_integration.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge.base import Document
from framework.knowledge.mixins.result_fusion import reciprocal_rank_fusion
from framework.knowledge.search_config import get_fusion_config

pytestmark = [pytest.mark.unit]

RRF_K = get_fusion_config("reciprocal_rank_fusion").k_parameter


def _doc(chunk_id: str, content: str = "passage", **metadata: Any) -> Document:
    return Document(id=chunk_id, content=content, metadata=metadata)


def test_a_chunk_in_two_lists_fuses_once_with_both_sources_and_their_metadata() -> None:
    fused = reciprocal_rank_fusion(
        [
            ("semantic", 1.0, [(_doc("policy:3", semantic_score=0.88), 0.88), (_doc("policy:7"), 0.5)]),
            ("keyword", 1.0, [(_doc("policy:3", fts_rank=0.12), 0.12)]),
        ]
    )

    assert [doc.id for doc, _score in fused] == ["policy:3", "policy:7"]
    shared = fused[0][0]
    assert shared.metadata["fusion_sources"] == ["semantic", "keyword"]
    assert shared.metadata["source"] == "both"
    assert shared.metadata["semantic_score"] == 0.88
    assert shared.metadata["fts_rank"] == 0.12
    assert fused[0][1] == pytest.approx(2.0 / (RRF_K + 1))
    assert fused[1][1] == pytest.approx(1.0 / (RRF_K + 2))
    assert fused[1][0].metadata["source"] == "semantic"


@pytest.mark.parametrize("same_text", [True, False])
def test_distinct_stored_chunks_stay_separate_evidence(same_text: bool) -> None:
    first = _doc("kb-a:source-a:0", "Manager approval is required before transfer.")
    second = _doc(
        "kb-b:source-b:0", first.content if same_text else "Manager approval is required before any transfer."
    )

    fused = reciprocal_rank_fusion([("semantic", 1.0, [(first, 0.9), (second, 0.8)]), ("keyword", 1.0, [(first, 0.7)])])

    assert [doc.id for doc, _score in fused] == [first.id, second.id]


def test_a_chunk_counts_once_per_list() -> None:
    fused = reciprocal_rank_fusion(
        [("semantic", 1.0, [(_doc("policy:3"), 0.88), (_doc("policy:3"), 0.86), (_doc("policy:4"), 0.80)])]
    )

    assert [(doc.id, score) for doc, score in fused] == [
        ("policy:3", pytest.approx(1.0 / (RRF_K + 1))),
        ("policy:4", pytest.approx(1.0 / (RRF_K + 2))),
    ]


def test_list_weights_scale_contributions_and_a_zero_weight_list_adds_nothing() -> None:
    fused = reciprocal_rank_fusion(
        [
            ("semantic", 0.25, [(_doc("semantic-hit"), 0.9)]),
            ("keyword", 0.75, [(_doc("keyword-hit"), 0.2)]),
            ("ignored", 0.0, [(_doc("ignored-hit"), 1.0)]),
        ],
        k=1,
    )

    assert [(doc.id, score) for doc, score in fused] == [("keyword-hit", 0.375), ("semantic-hit", 0.125)]


def test_rank_decides_order_not_incommensurate_raw_scores_and_ties_break_by_id() -> None:
    fused = reciprocal_rank_fusion(
        [
            ("semantic", 1.0, [(_doc("sem:0"), 0.82)]),
            ("keyword", 1.0, [(_doc("kw:0"), 0.99), (_doc("kw:1"), 0.95)]),
        ]
    )

    assert [doc.id for doc, _score in fused] == ["kw:0", "sem:0", "kw:1"]
