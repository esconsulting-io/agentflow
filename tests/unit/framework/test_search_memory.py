"""A single late search hit must not allocate a locator for every prior match."""

import tracemalloc

from agentflow_core.tool_results.result_bounding import result_search


def test_search_memory_is_page_sized_even_for_dense_matches():
    values = [{"field": "match"}] * 50_000
    tracemalloc.start()
    try:
        page = result_search(
            values,
            cache_id="cr_search",
            query="match",
            path="",
            budget_chars=10_000,
            offset=49_998,
            limit=1,
            start_char=None,
        )
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert page["total_matches"] == 50_000
    assert [hit["index"] for hit in page["matches"]] == [49_998]
    assert page["next_offset"] == 49_999
    assert peak < 2_000_000
