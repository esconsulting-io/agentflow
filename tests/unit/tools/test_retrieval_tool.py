import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.knowledge.citation_locator import build_kb_document_locator
from framework.knowledge.metadata_filters import matches_metadata_filters
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import retrieval as retrieval_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


async def _collect(generator):
    return [item async for item in generator]


async def test_retrieval_timeout_raises_tool_error_not_empty_success(monkeypatch):
    """Obs regression: tool-level timeout must fail loudly, not soft-succeed empty results.

    Deletion test: if the TimeoutError handler yields RetrievalResult(results=[]) again,
    this test fails. Soft-success hides search failure from the agent as "no evidence".
    """
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    async def _timeout_search(*_args, **_kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(retrieval_module.timeout_manager, "execute_with_timeout", _timeout_search)

    with pytest.raises(ToolError, match="timed out") as exc_info:
        await _collect(retrieval_module.retrieval(query="docs"))

    err = exc_info.value
    assert err.tool_name == "retrieval"
    assert err.error_type == "RETRIEVAL_TIMEOUT"
    assert err.is_retryable is True


async def test_retrieval_validates_limit(monkeypatch):
    captured: dict[str, object] = {}

    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    async def _fake_search_multiple_kbs(*, params, limit, **_kwargs):
        captured["params"] = params
        captured["limit"] = limit
        return {"results": [], "total_results": 0, "search_metadata": {"limit": limit}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    await _collect(retrieval_module.retrieval(query="docs", limit=12))

    assert captured["limit"] == 12
    assert captured["params"].top_k == 12

    with pytest.raises(ToolError, match="limit must be between"):
        await _collect(retrieval_module.retrieval(query="docs", limit=10000))

    with pytest.raises(ToolError, match="query cannot contain surrounding whitespace"):
        await _collect(retrieval_module.retrieval(query=" docs "))


@pytest.mark.parametrize("filter_case", ["none", "deep", "conflicting_id", "matching_id"])
async def test_retrieval_tool_searches_only_the_returned_source(monkeypatch, filter_case):
    """A copied source scopes both KB and document; an unassigned source cannot reach search."""
    kb_id = "a343bbf3-04f3-4815-8c35-3851fb98f3e4"
    other_kb_id = "120dc5b0-8cbd-4e07-8e79-79235f39bfc0"
    document_id = "original/原本"
    source = build_kb_document_locator(kb_id, document_id)
    filters = None
    if filter_case == "deep":
        filters = {"team-name": "platform"}
        for _ in range(8):
            filters = {"$and": [filters]}
    elif filter_case == "conflicting_id":
        filters = {"document_id": "derived"}
    elif filter_case == "matching_id":
        filters = {"document_id": {"$in": [document_id, "derived"]}}
    kbs = [SimpleNamespace(id=kb_id, name="Publications"), SimpleNamespace(id=other_kb_id, name="Other")]
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", AsyncMock(return_value=kbs))

    async def search(*, knowledge_bases, params, **_kwargs):
        records = [
            {"kb_id": owner, "chunk": {"id": identifier, "content": "Evidence", "metadata": {}}}
            for owner, identifier in [(kb_id, document_id), (kb_id, "derived"), (other_kb_id, document_id)]
            if owner in {kb.id for kb in knowledge_bases}
            and (
                params.metadata_filters is None
                or matches_metadata_filters(
                    {"document_id": identifier, "team-name": "platform"}, params.metadata_filters
                )
            )
        ]
        return {"results": records, "total_results": len(records), "search_metadata": {}}

    search_boundary = AsyncMock(side_effect=search)
    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", search_boundary)
    events = [
        event
        async for event in retrieval_module.retrieval.get().run(
            input=json.dumps(
                {"query": "evidence", "source": source, "search_type": "keyword", "metadata_filters": filters}
            ),
            runtime=build_tool_runtime_context(
                call_id="source-search", agent_id="assigned-agent", tenant_id="tenant-a"
            ),
            stream=False,
            verbose=False,
        )
    ]
    ends = [event for event in events if event.type == EventType.END]
    assert len(ends) == 1
    assert ends[0].content["result"]["results"] == (
        []
        if filter_case == "conflicting_id"
        else [{"kb_id": kb_id, "chunk": {"id": document_id, "content": "Evidence", "metadata": {}}}]
    )
    search_boundary.assert_awaited_once()
    with pytest.raises(ToolError) as caught:
        await _collect(retrieval_module.retrieval(query="evidence", source="kb://unassigned/source"))
    assert caught.value.error_type == "NOT_FOUND"
    assert caught.value.is_retryable is False
    assert search_boundary.await_count == 1


async def test_retrieval_removes_selected_kb_title_from_content_query(monkeypatch):
    captured: dict[str, object] = {}
    kb = SimpleNamespace(id="kb-1", name="BMW Supply Chain Operations Playbook")
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", AsyncMock(return_value=[kb]))

    async def _fake_search_multiple_kbs(*, params, **_kwargs):
        captured["query"] = params.query
        return {"results": [], "total_results": 0, "search_metadata": {}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    await _collect(
        retrieval_module.retrieval(
            query="BMW Supply Chain Operations Playbook: Tier 1 and Tier 2 standards",
            knowledge_bases=["kb-1"],
        )
    )

    assert captured["query"] == "Tier 1 and Tier 2 standards"


async def test_content_query_keeps_titles_for_unscoped_multi_kb_search():
    kbs = [
        SimpleNamespace(id="kb-1", name="Customer Success Playbook"),
        SimpleNamespace(id="kb-2", name="Engineering Handbook"),
    ]
    query = "Customer Success Playbook onboarding steps"

    assert retrieval_module._content_query_for_scope(query, kbs, explicit_scope=False) == query


async def test_content_query_keeps_title_only_and_single_word_queries():
    assert (
        retrieval_module._content_query_for_scope(
            "BMW Supply Chain Operations Playbook",
            [SimpleNamespace(id="kb-1", name="BMW Supply Chain Operations Playbook")],
            explicit_scope=True,
        )
        == "BMW Supply Chain Operations Playbook"
    )
    assert (
        retrieval_module._content_query_for_scope(
            "Support escalation policy",
            [SimpleNamespace(id="kb-2", name="Support")],
            explicit_scope=True,
        )
        == "Support escalation policy"
    )


async def test_retrieval_rejects_blank_query():
    with pytest.raises(ToolError, match="query is required"):
        await _collect(retrieval_module.retrieval(query="   "))


async def test_retrieval_rejects_non_exact_search_type():
    with pytest.raises(ToolError, match="search_type must be"):
        await _collect(retrieval_module.retrieval(query="docs", search_type=" HYBRID "))


async def test_retrieval_rejects_hidden_advanced_options():
    with pytest.raises(TypeError, match="unexpected keyword argument"):
        await _collect(retrieval_module.retrieval(query="docs", top_k=12))


async def test_retrieval_schema_bounds_limit():
    schema = retrieval_module.retrieval.get().input_schema_openai
    limit_schema = schema["properties"]["limit"]

    assert limit_schema["minimum"] == retrieval_module._MIN_RETRIEVAL_LIMIT
    assert limit_schema["maximum"] == retrieval_module._MAX_RETRIEVAL_LIMIT


async def test_retrieval_returns_each_hit_with_its_neighbouring_chunks(monkeypatch):
    """The tool asks for one neighbour each side and nests the neighbours under their hit.

    The result card and citation lookups keep reading the hits only; the model
    view reads the nested neighbours.
    """
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    def _chunk(index: int, *, context: bool) -> dict[str, object]:
        return {
            "id": f"kb-1:doc-1:{index}",
            "content": f"chunk {index}",
            "chunk_index": index,
            "citation_id": f"kb-1:kb-1:doc-1:{index}:{index}",
            "source": "kb://kb-1/doc-1",
            "document_id": "doc-1",
            "kb_id": "kb-1",
            "metadata": {"Header 1": "Guide", **({"is_context_chunk": True} if context else {})},
        }

    async def _fake_search_multiple_kbs(*, params, **_kwargs):
        captured["neighbours"] = params.neighboring_chunks_count
        results = [
            {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.9, "chunk": _chunk(4, context=False)},
            {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.5, "chunk": _chunk(5, context=True)},
            {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.5, "chunk": _chunk(3, context=True)},
        ]
        return {"results": results, "total_results": 3, "search_metadata": {"truncated": False}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    [result] = await _collect(retrieval_module.retrieval(query="guide"))

    assert captured["neighbours"] == 1
    assert result.total_results == 1
    assert [item["chunk"]["chunk_index"] for item in result.results] == [4]
    assert result.results[0]["chunk"]["context_chunks"] == [
        {
            "id": f"kb-1:doc-1:{index}",
            "content": f"chunk {index}",
            "chunk_index": index,
            "citation_id": f"kb-1:kb-1:doc-1:{index}:{index}",
            "source": "kb://kb-1/doc-1",
            "document_id": "doc-1",
            "kb_id": "kb-1",
            "section": "Guide",
        }
        for index in (3, 5)
    ]


async def test_retrieval_output_stays_complete_under_the_tool_event_cap(monkeypatch):
    """A search too large for the tool-event cap is trimmed, not cut to a preview the model view cannot read.

    Neighbours go first, lowest-ranked hit first; hits are dropped only after
    that, and the result says it was trimmed.
    """
    from framework.tools import tool as tool_module
    from framework.tools.result_serialization import model_visible_tool_result, tool_result_to_json_string

    cap = 60_000
    monkeypatch.setattr(retrieval_module, "MAX_TOOL_EVENT_CONTENT_CHARS", cap)
    monkeypatch.setattr(tool_module, "MAX_TOOL_EVENT_CONTENT_CHARS", cap)
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    def _chunk(doc: int, index: int, *, context: bool) -> dict[str, object]:
        return {
            "id": f"kb-1:doc-{doc}:{index}",
            "content": f"doc {doc} chunk {index} " + "x" * 4_000,
            "chunk_index": index,
            "citation_id": f"kb-1:kb-1:doc-{doc}:{index}:{index}",
            "source": f"kb://kb-1/doc-{doc}",
            "document_id": f"doc-{doc}",
            "kb_id": "kb-1",
            "metadata": {"is_context_chunk": True} if context else {},
        }

    async def _fake_search_multiple_kbs(**_kwargs):
        results = []
        for doc in range(20):
            results.append(
                {"kb_id": "kb-1", "kb_name": "Docs", "score": 1 - doc / 100, "chunk": _chunk(doc, 5, context=False)}
            )
        for doc in range(20):
            for index in (4, 6):
                results.append(
                    {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.1, "chunk": _chunk(doc, index, context=True)}
                )
        return {"results": results, "total_results": len(results), "search_metadata": {"truncated": False}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    [result] = await _collect(retrieval_module.retrieval(query="guide", limit=20))

    bounded = tool_module._bounded_tool_result_to_jsonable(result)
    assert not isinstance(bounded, tool_module._ClientBoundedToolResult)
    hit_docs = [item["chunk"]["document_id"] for item in result.results]
    assert hit_docs == [f"doc-{doc}" for doc in range(len(hit_docs))]
    assert 0 < len(hit_docs) < 20
    assert all("context_chunks" not in item["chunk"] for item in result.results)
    assert result.search_metadata["truncated"] is True
    assert result.search_metadata["omitted_for_size"] == {"results": 20 - len(hit_docs), "context_chunks": 40}

    assert "SerializationError" not in tool_result_to_json_string(bounded, tool_name="retrieval")
    model_view = model_visible_tool_result(bounded, tool_name="retrieval")
    assert len(model_view["results"]) == len(hit_docs)
    assert model_view["note"] == retrieval_module.SIZE_LIMITED_NOTE


async def test_retrieval_drops_neighbours_before_hits_to_fit_the_cap(monkeypatch):
    from framework.tools import tool as tool_module

    cap = 40_000
    monkeypatch.setattr(retrieval_module, "MAX_TOOL_EVENT_CONTENT_CHARS", cap)
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="kb-1", name="Docs")]),
    )

    def _chunk(doc: int, index: int, *, context: bool) -> dict[str, object]:
        return {
            "id": f"kb-1:doc-{doc}:{index}",
            "content": "y" * 3_000,
            "chunk_index": index,
            "source": f"kb://kb-1/doc-{doc}",
            "document_id": f"doc-{doc}",
            "kb_id": "kb-1",
            "metadata": {"is_context_chunk": True} if context else {},
        }

    async def _fake_search_multiple_kbs(**_kwargs):
        results = [
            {"kb_id": "kb-1", "kb_name": "Docs", "score": 1.0, "chunk": _chunk(d, 5, context=False)} for d in range(5)
        ]
        results += [
            {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.1, "chunk": _chunk(d, i, context=True)}
            for d in range(5)
            for i in (4, 6)
        ]
        return {"results": results, "total_results": len(results), "search_metadata": {"truncated": False}}

    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", _fake_search_multiple_kbs)

    [result] = await _collect(retrieval_module.retrieval(query="guide"))

    assert result.total_results == 5
    assert result.search_metadata["truncated"] is False
    kept = ["context_chunks" in item["chunk"] for item in result.results]
    assert kept[0] is True and kept[-1] is False
    assert kept == sorted(kept, reverse=True)
    assert not isinstance(tool_module._bounded_tool_result_to_jsonable(result), tool_module._ClientBoundedToolResult)


async def test_retrieval_rejects_malformed_filters_before_resource_work(monkeypatch):
    resource_work = AsyncMock(side_effect=AssertionError("Malformed metadata reached resource lookup"))
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", resource_work)
    with pytest.raises(ToolError) as caught:
        await _collect(retrieval_module.retrieval(query="evidence", metadata_filters={"amount": {"$in": 2}}))
    assert caught.value.error_type == "INVALID_ARGUMENT"
    assert caught.value.is_retryable is False
    resource_work.assert_not_awaited()
