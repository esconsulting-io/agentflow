from types import SimpleNamespace

import pytest

from framework.knowledge.multi_kb_search import nest_context_chunks
from tools.internal import retrieval as retrieval_module

pytestmark = [pytest.mark.unit]


def test_content_query_removes_selected_kb_title():
    kb = SimpleNamespace(id="kb-1", name="BMW Supply Chain Operations Playbook")

    assert (
        retrieval_module._content_query_for_scope(
            "BMW Supply Chain Operations Playbook: Tier 1 and Tier 2 standards",
            [kb],
            explicit_scope=True,
        )
        == "Tier 1 and Tier 2 standards"
    )


def test_content_query_keeps_titles_for_unscoped_multi_kb_search():
    kbs = [
        SimpleNamespace(id="kb-1", name="Customer Success Playbook"),
        SimpleNamespace(id="kb-2", name="Engineering Handbook"),
    ]
    query = "Customer Success Playbook onboarding steps"

    assert retrieval_module._content_query_for_scope(query, kbs, explicit_scope=False) == query


def test_content_query_keeps_title_only_and_single_word_queries():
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


def _fit(results: list[dict[str, object]], *, cap: int):
    search = {"results": results, "total_results": len(results), "search_metadata": {"truncated": False}}
    return retrieval_module._fit_to_tool_event_cap(
        nest_context_chunks(search, window=1),
        max_chars=cap - retrieval_module._TOOL_EVENT_HEADROOM_CHARS,
    )


def test_retrieval_output_stays_complete_under_the_tool_event_cap(monkeypatch):
    """A search too large for the tool-event cap is trimmed, not cut to a preview the model view cannot read.

    Neighbours go first, lowest-ranked hit first; hits are dropped only after
    that, and the result says it was trimmed.
    """
    from framework.tools import tool as tool_module
    from framework.tools.result_serialization import model_visible_tool_result, tool_result_to_json_string

    cap = 60_000
    monkeypatch.setattr(tool_module, "MAX_TOOL_EVENT_CONTENT_CHARS", cap)

    def _chunk(doc: int, index: int, *, context: bool) -> dict[str, object]:
        return {
            "id": f"kb-1:doc-{doc}:{index}",
            "content": f"doc {doc} chunk {index} " + "x" * 4_000,
            "chunk_index": index,
            "citation_id": f"kb-1:doc-{doc}:{index}",
            "source": f"kb://kb-1/doc-{doc}",
            "document_id": f"doc-{doc}",
            "kb_id": "kb-1",
            "metadata": {"is_context_chunk": True} if context else {},
        }

    results = [
        {"kb_id": "kb-1", "kb_name": "Docs", "score": 1 - doc / 100, "chunk": _chunk(doc, 5, context=False)}
        for doc in range(20)
    ]
    results += [
        {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.1, "chunk": _chunk(doc, index, context=True)}
        for doc in range(20)
        for index in (4, 6)
    ]

    result = _fit(results, cap=cap)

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


def test_retrieval_drops_neighbours_before_hits_to_fit_the_cap():
    from framework.tools import tool as tool_module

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

    results = [
        {"kb_id": "kb-1", "kb_name": "Docs", "score": 1.0, "chunk": _chunk(d, 5, context=False)} for d in range(5)
    ]
    results += [
        {"kb_id": "kb-1", "kb_name": "Docs", "score": 0.1, "chunk": _chunk(d, i, context=True)}
        for d in range(5)
        for i in (4, 6)
    ]

    result = _fit(results, cap=40_000)

    assert result.total_results == 5
    assert result.search_metadata["truncated"] is False
    kept = ["context_chunks" in item["chunk"] for item in result.results]
    assert kept[0] is True and kept[-1] is False
    assert kept == sorted(kept, reverse=True)
    assert not isinstance(tool_module._bounded_tool_result_to_jsonable(result), tool_module._ClientBoundedToolResult)
