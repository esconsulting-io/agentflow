"""API retrieval options retain typed filter values through runtime conversion."""

from agentflow_core.app.schemas.knowledge_bases import KBSearchRequest


def test_typed_filters_survive_search_request_conversion():
    filters = {"$or": [{"approved": False}, {"amount": 0}], "missing": {"$eq": None}}
    params = KBSearchRequest(query="source", metadata_filters=filters).to_search_params(conversation_history=None)
    assert params.metadata_filters == filters
    assert type(params.metadata_filters["$or"][0]["approved"]) is bool
    assert type(params.metadata_filters["$or"][1]["amount"]) is int
    assert params.metadata_filters["missing"]["$eq"] is None
