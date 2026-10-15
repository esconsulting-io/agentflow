"""API retrieval options retain typed filter values through runtime conversion."""

from app.schemas.knowledge_bases import KBSearchRequest, RetrievalOptions


def test_typed_filters_survive_direct_and_agent_request_conversion():
    filters = {"$or": [{"approved": False}, {"amount": 0}], "missing": {"$eq": None}}
    direct = KBSearchRequest(query="source", metadata_filters=filters).to_search_params()
    agent = RetrievalOptions(metadata_filters=filters).to_search_params(
        query="source",
        default_top_k=5,
        default_search_type="keyword",
        default_similarity_threshold=0.1,
        fallback_enable_query_rewrite=False,
    )
    for params in (direct, agent):
        assert params.metadata_filters == filters
        assert type(params.metadata_filters["$or"][0]["approved"]) is bool
        assert type(params.metadata_filters["$or"][1]["amount"]) is int
        assert params.metadata_filters["missing"]["$eq"] is None
