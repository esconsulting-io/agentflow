"""The knowledge-base search result the model reads, versus the one the UI reads."""

from __future__ import annotations

import copy
import json
from typing import Any

from framework.knowledge.base import Document
from framework.knowledge.multi_kb_search import _format_search_results, nest_context_chunks
from framework.knowledge.search_contract import build_search_contract_metadata
from framework.models.agent_models import RetrievalResult
from framework.tools.result_serialization import tool_result_to_json_string

_KB_ID = "kb-ops"
_FALCON_SOURCE = "kb://kb-ops/doc-falcon"
_HERON_SOURCE = "kb://kb-ops/doc-heron"


class _KB:
    id = _KB_ID
    name = "operations_handbooks"
    source_type = "file"


def _ingested_metadata(
    *,
    document_id: str,
    file_name: str,
    title: str,
    headers: list[str],
    section_headers: dict[str, str],
    chunk_index: int,
    author: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """Chunk metadata as ingestion and search stamp it, noise included."""
    return {
        "kb_id": _KB_ID,
        "document_id": document_id,
        "chunk_index": chunk_index,
        "document_uuid": f"uuid-{document_id}",
        "source_file": f"/var/folders/tmp/ingest_x1/{file_name}",
        "s3_key": f"knowledge_bases/{_KB_ID}/{file_name}",
        "file_name": file_name,
        "document_title": title,
        "section_title": title,
        "headers": headers,
        **section_headers,
        "document_author": author,
        "llm_summary": summary,
        "language": None,
        "keywords": [],
        "modified_date": "2026-09-23T21:04:29.017821",
        "created_date": "2026-09-23T21:04:29.017821",
        "last_modified": 1790211869.0178213,
        "kb_cache_fingerprint": "42492a5103c63646648a7217d3f69da00c4a345ef2a7ca82bb35de1ddd771a9f",
        "next_chunk_id": f"/var/folders/tmp/ingest_x1/{file_name}_{chunk_index + 1}",
        "prev_chunk_id": None,
        "rrf_score": 0.0164,
        "semantic_score": 0.73,
        "chunking_strategy": "markdown",
        "total_kb_chunks": 7,
        "file_size": 645,
    }


def _search_result(*, author: str | None = None, summary: str | None = None, errors: Any = None) -> dict[str, Any]:
    falcon = {
        "document_id": "doc-falcon",
        "file_name": "falcon_handbook.md",
        "title": "Project Falcon operating handbook",
        "headers": ["# Project Falcon operating handbook", "## Ownership", "## Finance"],
        "author": author,
        "summary": summary,
    }
    heron = {
        "document_id": "doc-heron",
        "file_name": "heron_runbook.md",
        "title": "Project Heron runbook",
        "headers": ["# Project Heron runbook", "## Ownership", "## Finance", "## Maintenance"],
    }
    documents = [
        Document(
            id=f"{_KB_ID}:falcon:1",
            content="All Falcon purchases are charged to budget code FAL-2291.",
            metadata=_ingested_metadata(
                **falcon,
                section_headers={"Header 2": "Finance", "Header 1": "Project Falcon operating handbook"},
                chunk_index=1,
            ),
        ),
        Document(
            id=f"{_KB_ID}:heron:1",
            content="All Heron purchases are charged to budget code HER-5510.",
            metadata=_ingested_metadata(
                **heron,
                section_headers={"Header 1": "Project Heron runbook", "Header 2": "Finance"},
                chunk_index=1,
            ),
        ),
        Document(
            id=f"{_KB_ID}:falcon:0",
            content="The escalation contact is Priya Raman.",
            metadata=_ingested_metadata(**falcon, section_headers={}, chunk_index=0),
        ),
        _neighbour(
            f"{_KB_ID}:falcon:2",
            "The deployment freeze starts on the second Thursday.",
            _ingested_metadata(
                **falcon,
                section_headers={"Header 1": "Project Falcon operating handbook", "Header 2": "Release policy"},
                chunk_index=2,
            ),
        ),
        _neighbour(
            f"{_KB_ID}:heron:0",
            "Project Heron is owned by Mateo Alvarez.",
            _ingested_metadata(
                **heron,
                section_headers={"Header 1": "Project Heron runbook", "Header 2": "Ownership"},
                chunk_index=0,
            ),
        ),
        _neighbour(
            f"{_KB_ID}:heron:2",
            "The maintenance window is Sunday 02:00-04:00 UTC.",
            _ingested_metadata(
                **heron,
                section_headers={"Header 1": "Project Heron runbook", "Header 2": "Maintenance"},
                chunk_index=2,
            ),
        ),
    ]
    results = _format_search_results(documents, [_KB()])
    search_metadata = build_search_contract_metadata(
        query="budget codes",
        search_type="hybrid",
        limit=5,
        similarity_threshold=0.45,
        multi_kb=True,
        processing_time_ms=12.5,
        knowledge_bases_searched=["operations_handbooks"],
        truncated=False,
        explanation="Fused rank across knowledge bases.",
    )
    search_metadata["errors"] = errors
    return nest_context_chunks(
        {"results": results, "total_results": len(results), "search_metadata": search_metadata}, window=1
    )


def _neighbour(chunk_id: str, content: str, metadata: dict[str, Any]) -> Document:
    """A chunk the search attached next to a hit, as context expansion marks it."""
    return Document(
        id=chunk_id,
        content=content,
        metadata={**metadata, "is_context_chunk": True, "context_distance": 1, "rrf_score": 0.008},
    )


def _falcon_document() -> dict[str, Any]:
    return {
        "kb_name": "operations_handbooks",
        "file_name": "falcon_handbook.md",
        "document_title": "Project Falcon operating handbook",
        "modified_date": "2026-09-23",
        "outline": ["# Project Falcon operating handbook", "## Ownership", "## Finance"],
    }


def test_model_view_reads_hits_in_context_passages() -> None:
    """The model reads each hit with its neighbours as one passage per document run.

    Adjacent hits of one document share a passage and no chunk is repeated;
    every chunk, neighbour or match, keeps the citation_id and chunk_index that
    cite it. Scores, internal identifiers, storage paths, fingerprints, sizes,
    dates other than the plain modified date, and search echoes never reach the
    model, and each document is described once.
    """
    model_view = json.loads(tool_result_to_json_string(_search_result(), tool_name="retrieval"))

    assert model_view == {
        "results": [
            {
                "source": _FALCON_SOURCE,
                "chunks": [
                    {
                        "content": "The escalation contact is Priya Raman.",
                        "citation_id": "kb-ops:kb-ops:falcon:0:0",
                        "chunk_index": 0,
                        "matched": True,
                    },
                    {
                        "content": "All Falcon purchases are charged to budget code FAL-2291.",
                        "citation_id": "kb-ops:kb-ops:falcon:1:1",
                        "chunk_index": 1,
                        "section": "Project Falcon operating handbook > Finance",
                        "matched": True,
                    },
                    {
                        "content": "The deployment freeze starts on the second Thursday.",
                        "citation_id": "kb-ops:kb-ops:falcon:2:2",
                        "chunk_index": 2,
                        "section": "Project Falcon operating handbook > Release policy",
                    },
                ],
            },
            {
                "source": _HERON_SOURCE,
                "chunks": [
                    {
                        "content": "Project Heron is owned by Mateo Alvarez.",
                        "citation_id": "kb-ops:kb-ops:heron:0:0",
                        "chunk_index": 0,
                        "section": "Project Heron runbook > Ownership",
                    },
                    {
                        "content": "All Heron purchases are charged to budget code HER-5510.",
                        "citation_id": "kb-ops:kb-ops:heron:1:1",
                        "chunk_index": 1,
                        "section": "Project Heron runbook > Finance",
                        "matched": True,
                    },
                    {
                        "content": "The maintenance window is Sunday 02:00-04:00 UTC.",
                        "citation_id": "kb-ops:kb-ops:heron:2:2",
                        "chunk_index": 2,
                        "section": "Project Heron runbook > Maintenance",
                    },
                ],
            },
        ],
        "documents": {
            _FALCON_SOURCE: _falcon_document(),
            _HERON_SOURCE: {
                "kb_name": "operations_handbooks",
                "file_name": "heron_runbook.md",
                "document_title": "Project Heron runbook",
                "modified_date": "2026-09-23",
                "outline": ["# Project Heron runbook", "## Ownership", "## Finance", "## Maintenance"],
            },
        },
        "truncated": False,
    }


def test_model_view_includes_optional_document_fields_and_errors_only_when_present() -> None:
    model_view = json.loads(
        tool_result_to_json_string(
            _search_result(author="Dana Whitfield", summary="How Falcon is run.", errors=["heron_kb timed out"]),
            tool_name="retrieval",
        )
    )

    assert model_view["documents"][_FALCON_SOURCE] == {
        **_falcon_document(),
        "author": "Dana Whitfield",
        "summary": "How Falcon is run.",
    }
    assert "author" not in model_view["documents"][_HERON_SOURCE]
    assert model_view["errors"] == ["heron_kb timed out"]


def test_serializing_for_the_model_leaves_the_ui_result_untouched() -> None:
    result = _search_result()
    before = copy.deepcopy(result)

    tool_result_to_json_string(result, tool_name="retrieval")

    assert result == before


def _jsonb_key_order(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _jsonb_key_order(value[key]) for key in sorted(value, key=lambda key: (len(key), key))}
    if isinstance(value, list):
        return [_jsonb_key_order(item) for item in value]
    return value


def test_live_and_replayed_search_messages_are_byte_identical() -> None:
    """The live tool message and its rebuild from the persisted JSONB row match.

    Any difference ends the provider prompt-cache read at this tool message on
    every later turn.
    """
    live = tool_result_to_json_string(RetrievalResult(**_search_result()), tool_name="retrieval")
    persisted = _jsonb_key_order(RetrievalResult(**_search_result()).model_dump(mode="json"))

    assert tool_result_to_json_string(persisted, tool_name="retrieval") == live


def test_a_failed_search_reaches_the_model_as_its_error() -> None:
    """A failed search's error payload is not a search result; the model must see the error itself."""
    error_payload = {
        "error_message": "Retrieval failed: Budget authority is awaiting cutover or recovery",
        "error_type": "RETRIEVAL_EXECUTION_ERROR",
        "error_source": "tool",
        "retryable": True,
        "executable": {"name": "retrieval", "role": "tool"},
    }

    model_message = json.loads(tool_result_to_json_string(error_payload, tool_name="retrieval", error_result=True))

    assert model_message["error_message"] == error_payload["error_message"]
    assert model_message["error_type"] == "RETRIEVAL_EXECUTION_ERROR"


def test_the_result_card_still_lists_only_the_hits() -> None:
    """Neighbours ride under their hit; the hits, their order and their count are unchanged."""
    result = _search_result()

    assert [item["chunk"]["citation_id"] for item in result["results"]] == [
        "kb-ops:kb-ops:falcon:0:0",
        "kb-ops:kb-ops:falcon:1:1",
        "kb-ops:kb-ops:heron:1:1",
    ]
    assert result["total_results"] == 3
    assert [
        [neighbour["chunk_index"] for neighbour in item["chunk"].get("context_chunks", [])]
        for item in result["results"]
    ] == [[], [2], [0, 2]]


def test_a_passage_shows_text_shared_by_overlapping_chunks_once() -> None:
    shared = "the freeze lasts forty-eight hours in total"
    result = _search_result()
    falcon_hit = result["results"][1]["chunk"]
    falcon_hit["content"] = "All Falcon purchases use FAL-2291, and " + shared
    falcon_hit["context_chunks"][0]["content"] = shared + ". Hotfixes need sign-off."

    model_view = json.loads(tool_result_to_json_string(result, tool_name="retrieval"))

    assert [chunk["content"] for chunk in model_view["results"][0]["chunks"][1:]] == [
        "All Falcon purchases use FAL-2291, and " + shared,
        ". Hotfixes need sign-off.",
    ]


def _hit(chunk: dict[str, Any], *, kb_name: str = "operations_handbooks") -> dict[str, Any]:
    return {"kb_id": _KB_ID, "kb_name": kb_name, "score": 0.5, "chunk": chunk}


def test_model_view_reads_chunks_whose_metadata_is_not_text() -> None:
    """Frontmatter and KB-level metadata are free-form; odd optional fields never cost the model the result.

    Lists read as comma-joined text, numbers as their digits, a date that is not
    ISO 8601 as written, and anything else is left out. A hit with no readable
    text is skipped, not the whole search.
    """
    chunk = {
        "content": "Falcon ships quarterly.",
        "chunk_index": 0,
        "citation_id": "kb-ops:falcon:0",
        "source": _FALCON_SOURCE,
        "metadata": {
            "document_author": ["Alice", "Bob"],
            "document_title": 2024,
            "modified_date": "March 3rd, 2024",
            "headers": "# Falcon",
            "Header 1": 7,
            "Header 2": {"nested": True},
            "file_name": None,
            "llm_summary": {"kb_level": "metadata"},
            "team": {"owner": ["ops"]},
        },
    }
    unreadable = {"content": None, "chunk_index": 1, "source": _FALCON_SOURCE, "metadata": {}}
    search = {
        "results": [_hit(chunk), _hit(unreadable), "not a hit"],
        "total_results": 3,
        "search_metadata": {"truncated": False},
    }

    model_view = json.loads(tool_result_to_json_string(search, tool_name="retrieval"))

    assert model_view == {
        "results": [
            {
                "source": _FALCON_SOURCE,
                "chunks": [
                    {
                        "content": "Falcon ships quarterly.",
                        "chunk_index": 0,
                        "citation_id": "kb-ops:falcon:0",
                        "section": "7",
                        "matched": True,
                    }
                ],
            }
        ],
        "documents": {
            _FALCON_SOURCE: {
                "kb_name": "operations_handbooks",
                "document_title": "2024",
                "modified_date": "March 3rd, 2024",
                "author": "Alice, Bob",
            }
        },
        "truncated": False,
    }


def test_a_search_persisted_before_the_truncated_flag_replays_as_untruncated() -> None:
    search = _search_result()
    del search["search_metadata"]["truncated"]

    model_view = json.loads(tool_result_to_json_string(search, tool_name="retrieval"))

    assert model_view["truncated"] is False
    assert len(model_view["results"]) == 2


def test_retrieval_outcomes_that_are_not_searches_reach_the_model_as_they_are() -> None:
    """Cancellation, denial and the size-capped preview are not search results; the view is not applied."""
    cancelled = {"cancelled": True, "reason": "user_cancelled", "message": "Tool call was cancelled."}
    size_preview = {"truncated": True, "original_type": "dict", "preview": '{"results":[', "omitted_chars": 9}

    for outcome in (cancelled, size_preview):
        message = json.loads(tool_result_to_json_string(outcome, tool_name="retrieval"))
        assert message == outcome


def test_a_search_the_view_cannot_project_falls_back_to_the_raw_result(monkeypatch) -> None:
    """The model never reads a serialization failure for a search; live and replay fall back alike."""
    import framework.tools.result_serialization as result_serialization

    def _broken_view(_result: Any) -> dict[str, Any]:
        raise ValueError("unprojectable")

    monkeypatch.setattr(result_serialization, "build_kb_search_model_view", _broken_view)

    live = tool_result_to_json_string(RetrievalResult(**_search_result()), tool_name="retrieval")
    persisted = _jsonb_key_order(RetrievalResult(**_search_result()).model_dump(mode="json"))

    assert "SerializationError" not in live
    assert json.loads(live)["total_results"] == 3
    assert tool_result_to_json_string(persisted, tool_name="retrieval") == live


def test_an_empty_search_tells_the_model_why() -> None:
    """A knowledge_bases filter that matched nothing says so instead of reading as an empty search."""
    explanation = "No knowledge bases available matching filter; no search was performed."
    search = {
        "results": [],
        "total_results": 0,
        "search_metadata": build_search_contract_metadata(
            query="budget codes",
            search_type="hybrid",
            limit=5,
            similarity_threshold=None,
            multi_kb=True,
            knowledge_bases_searched=[],
            truncated=False,
            explanation=explanation,
        ),
    }

    model_view = json.loads(tool_result_to_json_string(search, tool_name="retrieval"))

    assert model_view == {
        "results": [],
        "truncated": False,
        "explanation": explanation,
        "knowledge_bases_searched": [],
    }


def test_a_document_without_a_file_name_is_named_by_its_source_file() -> None:
    """URL, website and manual-text KBs record no file_name; their source_file names the document."""
    url_chunk = {
        "content": "Pricing starts at $10.",
        "chunk_index": 0,
        "source": "kb://kb-web/doc-pricing",
        "source_file": "https://example.com/pricing",
        "metadata": {},
    }
    ingested_chunk = {
        "content": "Upload notes.",
        "chunk_index": 0,
        "source": "kb://kb-ops/doc-notes",
        "source_file": "/var/folders/tmp/ingest_x1/notes.md",
        "metadata": {},
    }
    search = {"results": [_hit(url_chunk), _hit(ingested_chunk)], "search_metadata": {"truncated": False}}

    documents = json.loads(tool_result_to_json_string(search, tool_name="retrieval"))["documents"]

    assert documents["kb://kb-web/doc-pricing"]["file_name"] == "https://example.com/pricing"
    assert documents["kb://kb-ops/doc-notes"]["file_name"] == "notes.md"
