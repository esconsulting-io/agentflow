import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.schemas.knowledge_bases import (
    AgentKBSearchRequest,
    KBSearchRequest,
    RetrievalOptions,
    resolve_agent_retrieval_options,
)
from framework.models.kb_retrieval_options import KBRetrievalOptions


@pytest.mark.asyncio
@pytest.mark.parametrize("query_count", [1, 5])
@pytest.mark.parametrize("rewrite", [False, True])
async def test_agent_query_budget_caps_overproduced_variants(monkeypatch, query_count, rewrite):
    from framework.knowledge.search_orchestrator import QueryProcessor
    from framework.services.service_registry import ServiceRegistry

    llm = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps({"queries": [f"variant {i}" for i in range(10)]}))
                    )
                ]
            )
        )
    )
    monkeypatch.setitem(ServiceRegistry._services, "llm_service", llm)
    rewriter = SimpleNamespace(rewrite=AsyncMock(return_value="rewritten"))
    params = resolve_agent_retrieval_options(
        KBRetrievalOptions(query_count=query_count, enable_query_rewrite=rewrite), None
    ).to_search_params(
        query="original",
        default_top_k=10,
        default_search_type="hybrid",
        default_similarity_threshold=0.1,
        fallback_enable_query_rewrite=False,
    )

    _, queries = await QueryProcessor(SimpleNamespace(query_rewriter=rewriter)).process_query(params)

    primary = "rewritten" if rewrite else "original"
    expected = (["original"] if rewrite else []) + [primary] + [f"variant {i}" for i in range(query_count - 1)]
    assert queries == expected
    assert llm.create_chat_completion.await_count == int(query_count > 1)
    assert rewriter.rewrite.await_count == int(rewrite)


def test_kb_search_request_alpha_vector_weight_mismatch_raises():
    with pytest.raises(ValueError, match="alpha and vector_weight must match"):
        KBSearchRequest(
            query="test",
            alpha=0.25,
            vector_weight=0.5,
        )


def test_kb_search_request_normalizes_keyword_weight():
    req = KBSearchRequest(query="test", keyword_weight=0.3)

    assert req.vector_weight == pytest.approx(0.7)
    assert req.alpha == pytest.approx(0.7)
    assert req.keyword_weight == pytest.approx(0.3)


def test_kb_search_request_vector_and_keyword_weight_must_sum_to_one():
    with pytest.raises(ValueError, match="vector_weight and keyword_weight must sum"):
        KBSearchRequest(query="test", vector_weight=0.8, keyword_weight=0.4)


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


def test_agent_kb_search_request_uses_canonical_search_contract():
    req = AgentKBSearchRequest(query="support", vector_weight=0.7)

    params = req.to_search_params()

    assert params.top_k == 10
    assert params.search_type.value == "hybrid"
    assert params.enable_mmr is True
    assert params.mmr_lambda == 0.5
    assert params.neighboring_chunks_count == 0
    assert params.enable_surrounding_chunks is False
    assert params.alpha == 0.7


def test_retrieval_options_convert_to_search_params_with_defaults():
    options = RetrievalOptions(
        search_type="keyword",
        limit=4,
        metadata_filters={"region": "us"},
        neighboring_chunks_count=2,
        vector_weight=0.2,
    )

    params = options.to_search_params(
        query="support",
        default_top_k=10,
        default_search_type="hybrid",
        default_similarity_threshold=0.3,
        fallback_enable_query_rewrite=True,
        conversation_history=[{"role": "user", "content": "before"}],
    )

    assert params.query == "support"
    assert params.top_k == 4
    assert params.search_type.value == "keyword"
    assert params.metadata_filters == {"region": "us"}
    assert params.enable_query_rewrite is True
    assert params.enable_surrounding_chunks is True
    assert params.neighboring_chunks_count == 2
    assert params.alpha == 0.2
    assert params.conversation_history == [{"role": "user", "content": "before"}]


@pytest.mark.parametrize(
    "values",
    [
        {"limit": True},
        {"limit": "3"},
        {"limit": 21},
        {"limit": 0},
        {"neighboring_chunks_count": 11},
        {"neighboring_chunks_count": -1},
        {"query_count": 0},
        {"query_count": 6},
        {"query_count": 1.5},
        {"enable_query_rewrite": "false"},
        {"search_type": "bogus"},
        {"extra": 1},
    ],
)
def test_agent_retrieval_defaults_reject_invalid_options(values):
    with pytest.raises(ValueError):
        KBRetrievalOptions.model_validate(values)


def test_explicit_run_overrides_preserve_false_and_zero_over_agent_retrieval_defaults():
    defaults = KBRetrievalOptions(
        limit=3, neighboring_chunks_count=2, query_count=4, enable_query_rewrite=True, search_type="keyword"
    )
    options = resolve_agent_retrieval_options(
        defaults, RetrievalOptions(neighboring_chunks_count=0, query_count=1), explicit_query_rewrite=False
    )
    params = options.to_search_params(
        query="question",
        default_top_k=10,
        default_search_type="hybrid",
        default_similarity_threshold=0.1,
        fallback_enable_query_rewrite=True,
    )
    assert params.top_k == 3
    assert params.search_type.value == "keyword"
    assert params.neighboring_chunks_count == 0
    assert params.enable_surrounding_chunks is False
    assert params.enable_query_rewrite is False
    assert params.enable_query_expansion is False
    assert params.query_processor_config is None
    legacy = resolve_agent_retrieval_options(defaults, RetrievalOptions(enable_query_expansion=False))
    assert legacy.query_count is None
    assert legacy.enable_query_expansion is False
    with pytest.raises(ValueError, match="must agree"):
        RetrievalOptions(query_count=3, enable_query_expansion=False)
