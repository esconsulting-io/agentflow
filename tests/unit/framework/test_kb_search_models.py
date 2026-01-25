import pytest

from app.endpoints.knowledge_bases.models import KBSearchRequest


def test_kb_search_request_alpha_vector_weight_mismatch_raises():
    with pytest.raises(ValueError, match="alpha and vector_weight must match"):
        KBSearchRequest(
            query="test",
            alpha=0.25,
            vector_weight=0.5,
        )


def test_kb_search_request_neighboring_count_enables_surrounding_chunks():
    req = KBSearchRequest(query="test", neighboring_chunks_count=2, enable_surrounding_chunks=False)
    assert req.enable_surrounding_chunks is True
    assert req.neighboring_chunks_count == 2


def test_kb_search_request_query_is_stripped_and_non_empty():
    req = KBSearchRequest(query="   hello   ")
    assert req.query == "hello"

    with pytest.raises(ValueError, match="query cannot be empty"):
        KBSearchRequest(query="   ")


