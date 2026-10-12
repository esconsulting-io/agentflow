import asyncio
from datetime import UTC, datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from framework.exceptions import ToolError
from framework.models.executable import EventType
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture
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


async def test_retrieval_tool_searches_only_the_returned_source(monkeypatch):
    """A copied source scopes both KB and document; an unassigned source cannot reach search."""
    kb_id = "a343bbf3-04f3-4815-8c35-3851fb98f3e4"
    other_kb_id = "120dc5b0-8cbd-4e07-8e79-79235f39bfc0"
    document_id = "original/原本"
    source = retrieval_module.build_kb_document_locator(kb_id, document_id)
    kbs = [SimpleNamespace(id=kb_id, name="Publications"), SimpleNamespace(id=other_kb_id, name="Other")]
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", AsyncMock(return_value=kbs))

    async def search(*, knowledge_bases, params, **_kwargs):
        records = [
            {"kb_id": owner, "chunk": {"id": identifier, "content": "Evidence", "metadata": {}}}
            for owner, identifier in [(kb_id, document_id), (kb_id, "derived"), (other_kb_id, document_id)]
            if owner in {kb.id for kb in knowledge_bases}
            and (params.metadata_filters is None or identifier == params.metadata_filters["document_id"])
        ]
        return {"results": records, "total_results": len(records), "search_metadata": {}}

    search_boundary = AsyncMock(side_effect=search)
    monkeypatch.setattr(retrieval_module, "search_multiple_kbs", search_boundary)
    events = [
        event
        async for event in retrieval_module.retrieval.get().run(
            input=json.dumps({"query": "evidence", "source": source, "search_type": "keyword"}),
            runtime=build_tool_runtime_context(
                call_id="source-search", agent_id="assigned-agent", tenant_id="tenant-a"
            ),
            stream=False,
            verbose=False,
        )
    ]
    ends = [event for event in events if event.type == EventType.END]
    assert len(ends) == 1
    assert ends[0].content["result"]["results"] == [
        {"kb_id": kb_id, "chunk": {"id": document_id, "content": "Evidence", "metadata": {}}}
    ]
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


async def test_list_knowledge_bases_omits_plumbing_fields(monkeypatch):
    updated_at = datetime(2026, 7, 5, 12, 30, tzinfo=UTC)
    kb = SimpleNamespace(
        id="kb-1",
        name="Product Docs",
        description="Canonical product documentation",
        updated_at=updated_at,
        vector_db_type="pgvector",
        reranker_model="reranker",
        contextual_model="contextual",
        group="Product",
        tags=["docs"],
    )
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", AsyncMock(return_value=[kb]))
    monkeypatch.setattr(
        retrieval_module,
        "read_source_file_page",
        AsyncMock(side_effect=AssertionError("Unrequested file inventory read")),
    )
    monkeypatch.setattr(
        retrieval_module,
        "_get_kb_counts_from_database",
        AsyncMock(return_value={"kb-1": {"file_count": 2, "chunk_count": 12}}),
    )

    result = (await _collect(retrieval_module.list_knowledge_bases()))[0]

    assert "timestamp" not in result
    assert result["total_count"] == 1
    assert result["knowledge_bases"] == [
        {
            "id": "kb-1",
            "name": "Product Docs",
            "description": "Canonical product documentation",
            "file_count": 2,
            "chunk_count": 12,
            "updated_at": updated_at.isoformat(),
            "group": "Product",
            "tags": ["docs"],
        }
    ]
    assert "vector_db_type" not in result["knowledge_bases"][0]
    assert "enable_reranking" not in result["knowledge_bases"][0]
    assert "enable_contextual_retrieval" not in result["knowledge_bases"][0]


@pytest.mark.parametrize("source_count", [1, 20])
async def test_file_catalog_tool_returns_readable_links_in_one_page_call(monkeypatch, source_count):
    """The real tool schema/runtime must preserve source identity and use bounded I/O at either cardinality."""
    kb_id = "a343bbf3-04f3-4815-8c35-3851fb98f3e4"
    kb = SimpleNamespace(id=kb_id, name="Security publications")
    monkeypatch.setattr(retrieval_module, "_get_available_kbs", AsyncMock(return_value=[kb]))
    monkeypatch.setattr(
        retrieval_module, "_get_kb_counts_from_database", AsyncMock(side_effect=AssertionError("Unneeded count query"))
    )
    records = [
        SimpleNamespace(
            document_id=f"source-{index}",
            original_filename=f"publication-{index}.pdf",
            media_type="application/pdf",
            size_bytes=100,
            published_generation=UUID(kb_id),
            chunk_count=3,
        )
        for index in range(source_count)
    ]
    page_reader = AsyncMock(
        return_value=SimpleNamespace(
            sources=records,
            total_count=source_count + 1,
            inventory_managed=True,
            has_more=True,
            next_cursor=records[-1].document_id,
        )
    )
    monkeypatch.setattr(retrieval_module, "read_source_file_page", page_reader)
    runtime = build_tool_runtime_context(call_id="catalog-page", agent_id="assigned-agent", tenant_id="tenant-a")
    events = [
        event
        async for event in retrieval_module.list_knowledge_bases.get().run(
            input=json.dumps(
                {"documents_for": kb.name, "after_document_id": "previous", "filename_query": "publication"}
            ),
            runtime=runtime,
            stream=False,
            verbose=False,
        )
    ]
    ends = [event for event in events if event.type == EventType.END]
    assert len(ends) == 1
    result = ends[0].content["result"]
    assert result["knowledge_bases"][0]["id"] == kb_id
    inventory = result["knowledge_bases"][0]["documents"]
    assert inventory["files"] == [
        {
            "source": f"kb://{kb_id}/source-{index}",
            "file_name": f"publication-{index}.pdf",
            "media_type": "application/pdf",
            "size_bytes": 100,
            "indexed": True,
        }
        for index in range(source_count)
    ]
    assert inventory["next_cursor"] == records[-1].document_id
    assert inventory["has_more"] is True
    page_reader.assert_awaited_once()
    assert page_reader.call_args.kwargs["kb_id"] == UUID(kb_id)
    assert page_reader.call_args.kwargs["limit"] == 20
    assert page_reader.call_args.kwargs["after_document_id"] == "previous"
    assert page_reader.call_args.kwargs["filename_query"] == "publication"


async def test_file_catalog_rejects_inaccessible_kb_without_reading_inventory(monkeypatch):
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(return_value=[SimpleNamespace(id="visible-id", name="Visible")]),
    )
    page_reader = AsyncMock(side_effect=AssertionError("Unassigned KB inventory was accessed"))
    monkeypatch.setattr(retrieval_module, "read_source_file_page", page_reader)
    with pytest.raises(ToolError) as caught:
        await _collect(retrieval_module.list_knowledge_bases(documents_for="private-kb"))
    assert caught.value.error_type == "NOT_FOUND"
    assert caught.value.is_retryable is False
    page_reader.assert_not_awaited()


async def test_file_catalog_passes_signed_file_denials_before_metadata_paging(monkeypatch):
    """Dropping either ID or name decisions would expose a denied source link/name in the result."""
    kb_id = "a343bbf3-04f3-4815-8c35-3851fb98f3e4"
    principal = authenticated_principal_fixture(
        user_id="file-catalog-reader",
        tenant_name="tenant-a",
        token_use="runtime_session",
        runtime_provider="fake",
        runtime_scope_path=({"provider": "fake", "scopeType": "account", "scopeId": "a"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "partitioned",
                        "resource_type": "managed_file",
                        "resource_id": resource_id,
                        "binding_action": "remove",
                        "enabled": False,
                        "binding_document": {},
                        "scope_type": "account",
                        "scope_id": "a",
                    }
                    for resource_id in [f"{kb_id}/hidden-id", "secret.pdf"]
                ]
            }
        },
    )
    monkeypatch.setattr(retrieval_module, "get_auth_principal", lambda: principal)
    monkeypatch.setattr(
        retrieval_module, "_get_available_kbs", AsyncMock(return_value=[SimpleNamespace(id=kb_id, name="Docs")])
    )
    records = [
        SimpleNamespace(
            document_id=identifier,
            original_filename=filename,
            media_type="application/pdf",
            size_bytes=100,
            published_generation=UUID(kb_id),
            chunk_count=1,
        )
        for identifier, filename in [
            ("hidden-id", "private.pdf"),
            ("hidden-name", "secret.pdf"),
            ("public", "public.pdf"),
        ]
    ]

    async def scoped_inventory(**kwargs):
        visible = [
            s
            for s in records
            if s.document_id not in kwargs["denied_document_ids"]
            and s.original_filename not in kwargs["denied_file_names"]
        ]
        return SimpleNamespace(
            sources=visible, total_count=len(visible), inventory_managed=True, has_more=False, next_cursor=None
        )

    monkeypatch.setattr(retrieval_module, "read_source_file_page", scoped_inventory)
    result = (await _collect(retrieval_module.list_knowledge_bases(documents_for=kb_id)))[0]
    inventory = result["knowledge_bases"][0]["documents"]
    assert inventory["total_count"] == 1
    assert inventory["files"] == [
        {
            "source": f"kb://{kb_id}/public",
            "file_name": "public.pdf",
            "media_type": "application/pdf",
            "size_bytes": 100,
            "indexed": True,
        }
    ]


async def test_file_catalog_output_budget_keeps_a_real_continuation_cursor(monkeypatch):
    """Large escaped IDs must page, not become an unreadable native preview stub or skip omitted files."""
    kb_id = "a343bbf3-04f3-4815-8c35-3851fb98f3e4"
    monkeypatch.setattr(retrieval_module, "MAX_TOOL_EVENT_CONTENT_CHARS", 16384)
    monkeypatch.setattr(
        retrieval_module, "_get_available_kbs", AsyncMock(return_value=[SimpleNamespace(id=kb_id, name="Docs")])
    )
    records = [
        SimpleNamespace(
            document_id="d" * 250 + str(index),
            original_filename="f" * 250,
            media_type="m" * 250,
            size_bytes=100,
            published_generation=UUID(kb_id),
            chunk_count=1,
        )
        for index in range(20)
    ]
    monkeypatch.setattr(
        retrieval_module,
        "read_source_file_page",
        AsyncMock(
            return_value=SimpleNamespace(
                sources=records,
                total_count=20,
                inventory_managed=True,
                has_more=False,
                next_cursor=None,
            )
        ),
    )
    result = (await _collect(retrieval_module.list_knowledge_bases(documents_for=kb_id)))[0]
    inventory = result["knowledge_bases"][0]["documents"]
    returned = len(inventory["files"])
    assert 0 < returned < 20
    assert inventory["has_more"] is True
    assert inventory["next_cursor"] == records[returned - 1].document_id
    assert retrieval_module._encoded_chars(result) <= (
        retrieval_module.MAX_TOOL_EVENT_CONTENT_CHARS - retrieval_module._TOOL_EVENT_HEADROOM_CHARS
    )


async def test_list_knowledge_bases_raises_tool_error_on_db_failure(monkeypatch):
    monkeypatch.setattr(
        retrieval_module,
        "_get_available_kbs",
        AsyncMock(side_effect=RuntimeError("database unavailable")),
    )

    with pytest.raises(ToolError, match="Failed to list knowledge bases"):
        await _collect(retrieval_module.list_knowledge_bases())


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
