import pytest

from agentflow_core.app.schemas.knowledge_bases import KBSearchRequest
from agentflow_core.knowledge.kb_retrieval_options import (
    KBRetrievalOptions,
)

pytestmark = pytest.mark.usefixtures("mini_model_policy_for_tenant_a")


@pytest.mark.parametrize("field", ["vector_weight", "keyword_weight", "filters_sql"])
def test_kb_search_request_rejects_fields_outside_its_contract(field):
    with pytest.raises(ValueError, match=field):
        KBSearchRequest.model_validate({"query": "test", field: 0.5})


def test_kb_search_request_neighboring_count_enables_surrounding_chunks():
    params = KBSearchRequest(
        query="test", neighboring_chunks_count=2, enable_surrounding_chunks=False
    ).to_search_params(conversation_history=None)
    assert params.enable_surrounding_chunks is True
    assert params.neighboring_chunks_count == 2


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
