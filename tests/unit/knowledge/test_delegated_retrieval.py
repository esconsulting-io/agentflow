from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.execution.runtime_context import RuntimeContext
from framework.knowledge import delegated_retrieval
from tools.internal import retrieval


@pytest.mark.asyncio
async def test_tool_only_preserves_the_childs_authorized_intersection_without_search(monkeypatch):
    lookup = AsyncMock(
        return_value=retrieval._KnowledgeBaseResolution(
            [SimpleNamespace(id="allowed"), SimpleNamespace(id="outside")], [], []
        )
    )
    search = AsyncMock()
    monkeypatch.setattr(retrieval, "_resolve_searchable_knowledge_bases", lookup)
    monkeypatch.setattr(delegated_retrieval, "search_multiple_kbs", search)
    context = RuntimeContext(retrieval_mode="tool_calls", knowledge_bases=["allowed"])
    await delegated_retrieval.prepare_delegated_knowledge("child-agent", "refund policy", context)
    lookup.assert_awaited_once_with(["allowed"], agent_id="child-agent")
    assert context.knowledge_bases == ["allowed"]
    search.assert_not_awaited()
    assert context.user_prompt_prefix_blocks == []


@pytest.mark.asyncio
async def test_explicit_no_knowledge_survives_background_delegation_without_any_lookup(monkeypatch):
    lookup = AsyncMock()
    monkeypatch.setattr(retrieval, "_resolve_searchable_knowledge_bases", lookup)
    context = RuntimeContext(retrieval_mode="both", knowledge_bases=[])
    await delegated_retrieval.prepare_delegated_knowledge("child-agent", "refund policy", context)
    lookup.assert_not_awaited()
    assert context.knowledge_bases == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["automatic", "both"])
async def test_delegated_automatic_search_injects_only_authorized_knowledge(monkeypatch, mode):
    lookup = AsyncMock(
        return_value=retrieval._KnowledgeBaseResolution(
            [SimpleNamespace(id="allowed"), SimpleNamespace(id="outside")], [], []
        )
    )
    search = AsyncMock(
        return_value={
            "results": [
                {
                    "kb_id": "allowed",
                    "kb_name": "Policies",
                    "chunk": {"content": "Refunds require notice.", "chunk_index": 0},
                }
            ],
            "total_results": 1,
        }
    )
    monkeypatch.setattr(retrieval, "_resolve_searchable_knowledge_bases", lookup)
    monkeypatch.setattr(delegated_retrieval, "search_multiple_kbs", search)
    context = RuntimeContext(retrieval_mode=mode, knowledge_bases=["allowed"])
    await delegated_retrieval.prepare_delegated_knowledge("child-agent", "refund policy", context)
    assert [kb.id for kb in search.call_args.kwargs["knowledge_bases"]] == ["allowed"]
    assert context.knowledge_bases == ["allowed"]
    assert "Refunds require notice." in "".join(context.user_prompt_prefix_blocks)
    assert context.for_child_agent().user_prompt_prefix_blocks == []


@pytest.mark.asyncio
async def test_delegated_load_failure_warns_instead_of_presenting_an_empty_search(monkeypatch):
    lookup = AsyncMock(return_value=retrieval._KnowledgeBaseResolution([], [SimpleNamespace(kb_id="failed")], []))
    search = AsyncMock()
    monkeypatch.setattr(retrieval, "_resolve_searchable_knowledge_bases", lookup)
    monkeypatch.setattr(delegated_retrieval, "search_multiple_kbs", search)
    context = RuntimeContext(retrieval_mode="both")
    await delegated_retrieval.prepare_delegated_knowledge("child-agent", "refund policy", context)
    assert context.knowledge_bases == []
    assert "could not be loaded" in "".join(context.user_prompt_reminder_blocks)
    search.assert_not_awaited()
