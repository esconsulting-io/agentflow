"""Malformed relevance thresholds cannot disable filtering or silently suppress evidence."""

import pytest

from agentflow_core.knowledge.search_models import SearchParams


@pytest.mark.parametrize("threshold", [-0.1, 1.1, float("nan"), float("inf"), -float("inf"), True, "0.5"])
def test_search_rejects_invalid_similarity_threshold(threshold):
    with pytest.raises(ValueError, match="similarity_threshold must be a finite number between 0.0 and 1.0"):
        SearchParams(query="policy", similarity_threshold=threshold)


@pytest.mark.parametrize("threshold", [0, 0.45, 1])
def test_search_preserves_valid_similarity_threshold(threshold):
    assert SearchParams(query="policy", similarity_threshold=threshold).similarity_threshold == threshold
