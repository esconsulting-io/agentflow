import pytest

from agentflow_core.citations.citation_locator import (
    build_kb_chunk_locator,
    build_kb_document_locator,
    parse_kb_document_locator,
)
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.multi_kb_search import _format_search_results
from agentflow_core.knowledge.search_contract import (
    build_search_contract_metadata,
    score_kind_for_search,
    threshold_applied_to,
)


def test_search_contract_labels_primary_score_and_threshold_branch() -> None:
    assert score_kind_for_search("semantic") == "cosine_similarity"
    assert score_kind_for_search("keyword") == "bm25"
    assert score_kind_for_search("hybrid") == "rrf"
    assert score_kind_for_search("semantic", multi_kb=True) == "rrf"
    assert threshold_applied_to("semantic") == "all_results"
    assert threshold_applied_to("keyword") == "none"
    assert threshold_applied_to("hybrid") == "semantic_branch"


def test_hybrid_contract_explains_that_lexical_matches_survive_threshold() -> None:
    metadata = build_search_contract_metadata(
        query="retention",
        search_type="hybrid",
        limit=10,
        similarity_threshold=0.1,
    )

    assert metadata["score_kind"] == "rrf"
    assert metadata["threshold_applied_to"] == "semantic_branch"
    assert "lexical matches can still appear" in metadata["explanation"]
    assert "PostgreSQL FTS" in metadata["explanation"]


def test_keyword_contract_names_fts_qualification_without_a_numeric_cutoff() -> None:
    metadata = build_search_contract_metadata(
        query="retention policy",
        search_type="keyword",
        limit=5,
        similarity_threshold=0.9,
    )

    assert metadata["threshold_applied_to"] == "none"
    assert "PostgreSQL FTS qualification" in metadata["explanation"]
    assert "numeric lexical cutoff" in metadata["explanation"]


def test_citation_locator_is_stable_and_rejects_missing_parts() -> None:
    assert build_kb_chunk_locator("kb-1", "chunk-7", 3) == "kb-1:chunk-7:3"
    assert build_kb_chunk_locator("kb-1", "kb-1:doc-uuid:3", 3) == "kb-1:kb-1:doc-uuid:3:3"
    assert build_kb_chunk_locator("kb-1", "chunk-7", "3") == "kb-1:chunk-7:3"
    assert build_kb_chunk_locator("kb-1", "chunk-7", None) is None
    assert build_kb_chunk_locator("kb-1", "chunk-7", -1) is None
    assert build_kb_chunk_locator("kb-1", "chunk-7", 3.0) is None
    assert build_kb_chunk_locator("kb-1", "chunk-7", "not-an-index") is None


def test_kb_document_locator_round_trips_persisted_document_ids() -> None:
    document_id = "https://example.com/path?a=1#section"
    locator = build_kb_document_locator("kb:one", document_id)

    assert locator == "kb://kb%3Aone/https%3A%2F%2Fexample.com%2Fpath%3Fa%3D1%23section"
    assert parse_kb_document_locator(locator) == ("kb:one", document_id)


def test_kb_document_locator_rejects_raw_slashes_and_noncanonical_encoding() -> None:
    for locator in (
        "kb://kb-1/https://example.com/path",
        "kb://kb-1/https%3a%2f%2fexample.com%2fpath",
        "kb://kb-1/https%3A%2F%2Fexample.com%2Fpath%ZZ",
    ):
        try:
            parse_kb_document_locator(locator)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected strict locator rejection: {locator}")


def test_multi_kb_result_has_rrf_score_kind_and_canonical_locator() -> None:
    class _KB:
        id = "kb-1"
        name = "Docs"
        source_type = "file"

    results = _format_search_results(
        [
            Document(
                id="chunk-7",
                content="answer",
                metadata={
                    "kb_id": "kb-1",
                    "document_id": "doc-1",
                    "chunk_index": 3,
                    "rrf_score": 0.0328,
                    "semantic_score": 0.82,
                    "lexical_rank": 0.61,
                    "source_file": "guide.md",
                    "s3_key": "knowledge_bases/kb-1/guide.md",
                },
            )
        ],
        [_KB()],
    )

    chunk = results[0]["chunk"]
    assert results[0]["score"] == 0.0328
    assert chunk["score_kind"] == "rrf"
    assert chunk["citation_id"] == "kb-1:chunk-7:3"
    assert chunk["rrf_score"] == 0.0328
    assert chunk["semantic_score"] == 0.82
    assert chunk["bm25_score"] == 0.61
    assert chunk["metadata"]["semantic_score"] == 0.82
    assert chunk["metadata"]["bm25_score"] == 0.61
    assert "lexical_rank" not in chunk["metadata"]
    assert "fts_rank" not in chunk["metadata"]
    assert chunk["source"] == "kb://kb-1/doc-1"
    assert chunk["viewer_locator"] == {
        "source": "knowledge_base",
        "kb_id": "kb-1",
        "document_id": "doc-1",
    }


def test_missing_stored_identities_never_get_fabricated_document_or_chunk_citations() -> None:
    class _KB:
        id = "kb-1"
        name = "Docs"
        source_type = "file"

    results = _format_search_results(
        [Document(id="chunk-7", content="answer", metadata={"kb_id": "kb-1", "doc_id": "alias", "score": 0.1})],
        [_KB()],
    )

    assert results[0]["chunk"]["chunk_index"] == 0
    assert "citation_id" not in results[0]["chunk"]
    assert "viewer_locator" not in results[0]["chunk"]
    assert "document_id" not in results[0]["chunk"]
    assert "source" not in results[0]["chunk"]


def test_multi_kb_result_requires_the_stamped_kb_id() -> None:
    class _KB:
        id = "kb-1"
        name = "Docs"
        source_type = "file"

    with pytest.raises(ValueError, match="missing stamped kb_id"):
        _format_search_results([Document(id="chunk-7", content="answer", metadata={"kb_name": "Docs"})], [_KB()])


def test_multi_kb_result_omits_viewer_locator_without_an_addressable_source() -> None:
    class _KB:
        id = "kb-1"
        name = "Docs"
        source_type = "file"

    results = _format_search_results(
        [
            Document(
                id="chunk-7",
                content="answer",
                metadata={
                    "kb_id": "kb-1",
                    "document_id": "doc-1",
                    "chunk_index": 3,
                    "source_file": "guide.md",
                },
            )
        ],
        [_KB()],
    )

    chunk = results[0]["chunk"]
    assert chunk["source"] == "kb://kb-1/doc-1"
    assert "viewer_locator" not in chunk


def test_multi_kb_result_emits_readable_source_for_legacy_document_id() -> None:
    """Persisted pre-canonical ids remain readable until an explicit migration."""

    class _KB:
        id = "kb-1"
        name = "Docs"
        source_type = "file"

    results = _format_search_results(
        [
            Document(
                id="chunk-7",
                content="answer",
                metadata={
                    "kb_id": "kb-1",
                    "document_id": "https://example.com/legacy",
                    "chunk_index": 3,
                    "source_file": "https://example.com/legacy",
                },
            )
        ],
        [_KB()],
    )

    chunk = results[0]["chunk"]
    assert chunk["source"] == "kb://kb-1/https%3A%2F%2Fexample.com%2Flegacy"
    assert chunk["document_id"] == "https://example.com/legacy"


def test_multi_kb_result_emits_viewer_locator_for_reconstructable_web_source() -> None:
    class _KB:
        id = "kb-1"
        name = "Website"
        source_type = "website"

    results = _format_search_results(
        [
            Document(
                id="chunk-7",
                content="answer",
                metadata={
                    "kb_id": "kb-1",
                    "document_id": "doc-1",
                    "chunk_index": 3,
                    "source_file": "https://example.com/guide",
                },
            )
        ],
        [_KB()],
    )

    assert results[0]["chunk"]["viewer_locator"] == {
        "source": "knowledge_base",
        "kb_id": "kb-1",
        "document_id": "doc-1",
    }
