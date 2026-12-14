"""API retrieval options retain typed filter values through runtime conversion."""

from app.schemas.knowledge_bases import KBSearchRequest
from framework.knowledge.kb_retrieval_options import (
    KBRetrievalOptions,
    RetrievalOptions,
    resolve_agent_retrieval_options,
)


def test_typed_filters_survive_direct_and_agent_request_conversion():
    filters = {"$or": [{"approved": False}, {"amount": 0}], "missing": {"$eq": None}}
    direct = KBSearchRequest(query="source", metadata_filters=filters).to_search_params(conversation_history=None)
    agent = resolve_agent_retrieval_options(
        KBRetrievalOptions(), RetrievalOptions(metadata_filters=filters)
    ).to_search_params(query="source", conversation_history=None)
    for params in (direct, agent):
        assert params.metadata_filters == filters
        assert type(params.metadata_filters["$or"][0]["approved"]) is bool
        assert type(params.metadata_filters["$or"][1]["amount"]) is int
        assert params.metadata_filters["missing"]["$eq"] is None
