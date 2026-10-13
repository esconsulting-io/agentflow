"""Automatic context retrieval is opt-in; disabling it preserves the KB tool scope."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from xml.etree import ElementTree

from pydantic import ValidationError
import pytest

from app.endpoints.chat_preparation import _prepare_enriched_llm_input, _search_knowledge_bases_best_effort
from app.endpoints.shared import AgentConfigUpdate, BaseAgentRequest
from app.endpoints.subagents import SubAgentUpdateRequest
from framework.context.tool_context import current_request_cache, get_knowledge_bases, set_knowledge_bases
from framework.models.agent_models import AgentConfig
from tools.internal import retrieval as retrieval_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize("enabled", [False, True])
async def test_automatic_search_gates_context_without_removing_tool_scope(monkeypatch, enabled):
    """Off must suppress pre-turn retrieval while a subsequent tool search still succeeds."""
    config = AgentConfig(name="DocsAgent", automatic_kb_search=enabled)
    request = BaseAgentRequest(
        message="What is our policy?",
        message_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        knowledge_bases=["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"],
    )
    hit = {
        "kb_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        "kb_name": "Policies",
        "chunk": {
            "id": "chunk-1",
            "document_id": "doc-1",
            "content": "Policy evidence",
            "chunk_index": 0,
            "citation_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb:chunk-1:0",
            "source": "kb://bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb/doc-1",
            "metadata": {"chunk_index": 0, "file_name": "policy.txt"},
        },
    }
    search_result = {"results": [hit], "total_results": 1, "search_metadata": {}}
    search = AsyncMock(return_value=search_result)
    monkeypatch.setattr("app.endpoints.chat_preparation.search_knowledge_bases_by_ids", search)
    cache_token = current_request_cache.set({})
    set_knowledge_bases(["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"])
    try:
        outcome = await _search_knowledge_bases_best_effort(
            request,
            ["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"],
            automatic_kb_search=config.automatic_kb_search,
            conversation_history_for_rewrite=None,
            failure_label="KB search",
        )
        enriched, metadata, _ = _prepare_enriched_llm_input(
            request,
            kb_results=outcome.results,
            file_contents=[],
            all_entities=[],
            unavailable=[],
        )
        assert outcome.warnings == []
        if enabled:
            assert search.await_count == 1
            assert "Policy evidence" in enriched
            citation = ElementTree.fromstring(f"<root>{enriched}</root>").find(".//result")
            assert citation is not None
            assert citation.attrib["file"] == "policy.txt"
            assert citation.attrib["id"] == hit["chunk"]["citation_id"]
            assert citation.attrib["chunk_index"] == "0"
            assert "filename" not in citation.attrib
            assert metadata["kb_results"] == {
                "kb_ids": ["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"],
                "total": 1,
                "included": 1,
            }
        else:
            search.assert_not_awaited()
            assert enriched == request.message
            assert metadata is None
        assert get_knowledge_bases() == ["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"]
        # Search and catalog boundaries are mocked; the tool's own scope handling and dispatch are real.
        kb = SimpleNamespace(
            id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", name="Policies", created_by_user_id=None, is_public=True
        )
        monkeypatch.setattr(retrieval_module, "list_registered_knowledge_bases", AsyncMock(return_value=[kb]))
        tool_search = AsyncMock(return_value=search_result)
        monkeypatch.setattr(retrieval_module, "search_multiple_kbs", tool_search)
        results = [
            result
            async for result in retrieval_module.retrieval(
                query="policy", knowledge_bases=["bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"]
            )
        ]
        assert tool_search.await_count == 1
        assert results[-1].results[0]["chunk"]["content"] == "Policy evidence"
    finally:
        current_request_cache.reset(cache_token)


async def test_new_agent_defaults_to_tool_only_kb_access():
    assert AgentConfig(name="DocsAgent").automatic_kb_search is False


@pytest.mark.parametrize("model", [AgentConfigUpdate, SubAgentUpdateRequest])
@pytest.mark.parametrize("value", [None, "true", "false", 0, 1])
async def test_agent_settings_reject_non_boolean_automatic_search(model, value):
    with pytest.raises(ValidationError) as error:
        model(automatic_kb_search=value)
    assert "automatic_kb_search" in str(error.value)
