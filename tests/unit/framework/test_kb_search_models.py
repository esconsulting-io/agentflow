from pathlib import Path

import pytest

from app.endpoints.knowledge_bases.models import AgentKBSearchRequest, KBSearchRequest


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


def test_kb_search_request_converts_to_search_params():
    history = [{"role": "user", "content": "previous question"}]
    req = KBSearchRequest(
        query="support",
        limit=7,
        search_type="semantic",
        enable_query_rewrite=True,
        neighboring_chunks_count=2,
        alpha=0.25,
        rrf_k=12,
    )

    params = req.to_search_params(conversation_history=history)

    assert params.query == "support"
    assert params.top_k == 7
    assert params.search_type.value == "semantic"
    assert params.enable_query_rewrite is True
    assert params.enable_surrounding_chunks is True
    assert params.neighboring_chunks_count == 2
    assert params.alpha == 0.25
    assert params.rrf_k == 12
    assert params.conversation_history == history


def test_agent_kb_search_request_keeps_legacy_defaults_when_converted():
    req = AgentKBSearchRequest(query="support")

    params = req.to_search_params()

    assert params.top_k == 10
    assert params.search_type.value == "hybrid"
    assert params.enable_mmr is False
    assert params.mmr_lambda == 0.7
    assert params.neighboring_chunks_count == 1
    assert params.enable_surrounding_chunks is True


def test_framework_multi_kb_search_does_not_import_endpoint_helpers():
    source = Path("framework/knowledge/multi_kb_search.py").read_text()

    assert "app.endpoints" not in source
