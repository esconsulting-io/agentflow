"""Missing answers must lower retrieval scores instead of disappearing from the denominator."""

import pytest

from tests.fixtures.retrieval_metrics import labelled_relevance_metrics, relevance_metrics


def test_rank_metrics_include_misses_and_discount_lower_relevant_results():
    assert relevance_metrics([1, 2, 10, None]) == pytest.approx(
        {
            "hit@1": 0.25,
            "mrr": 0.4,
            "recall@5": 0.5,
            "recall@10": 0.75,
            "ndcg@5": 0.4077324383928644,
            "ndcg@10": 0.47999864497233635,
        }
    )
    # The second query has no result; a lower-grade answer must not count as the whole first query.
    scores = labelled_relevance_metrics([["secondary"], []], [{"primary": 3, "secondary": 1}, {"missing": 2}])
    assert scores["recall@5"] == 0.25
    assert scores["recall@10"] == 0.25
    assert scores["hit@1"] == scores["mrr"] == 0.5
    assert scores["ndcg@5"] == scores["ndcg@10"] == pytest.approx(0.06552281519378265)
