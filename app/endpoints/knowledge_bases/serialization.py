"""
Serialization helpers for Knowledge Base API responses.

The framework's `Document` model is rich and flexible; these helpers provide a
stable, frontend-friendly shape without duplicating conversion logic across endpoints.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.knowledge.citation_locator import (
    build_kb_chunk_locator,
    build_kb_document_locator,
    explicit_chunk_index,
)
from framework.knowledge.document_source import (
    build_knowledge_base_viewer_locator,
    document_viewer_is_addressable,
)


def _is_pydantic_model(obj: Any) -> bool:
    return hasattr(obj, "model_dump") and callable(obj.model_dump)


def document_to_chunk(
    doc: Any,
    *,
    kb_id: str | None = None,
    score_kind: str | None = None,
    default_source_type: str | None = None,
) -> dict[str, Any]:
    """
    Convert a knowledge `Document` (or dict-like) into a UI-friendly "chunk" dict.

    Output shape intentionally matches the existing `/api/v1/knowledge-bases/{knowledge_base_id}/search`
    frontend contract:
    - id, content, metadata
    - source_file, chunk_index, char_count, word_count
    """

    if _is_pydantic_model(doc):
        chunk_data = doc.model_dump()
    elif isinstance(doc, Mapping):
        chunk_data = dict(doc)
    else:
        # Very defensive fallback; should be rare.
        chunk_data = {
            "id": getattr(doc, "id", ""),
            "content": getattr(doc, "content", ""),
            "metadata": getattr(doc, "metadata", {}) or {},
        }

    content = chunk_data.get("content") or ""
    metadata = chunk_data.get("metadata") or {}
    metadata = dict(metadata)
    # Strip internal-only fields (embedding is large and only used for MMR)
    metadata.pop("embedding", None)
    metadata.pop("managed_by", None)
    for key in tuple(metadata):
        if key.startswith("ownership_"):
            metadata.pop(key, None)
    adapter_fts_rank = metadata.get("fts_rank")
    if adapter_fts_rank is None:
        adapter_fts_rank = chunk_data.get("fts_rank")
    legacy_lexical_rank = metadata.get("lexical_rank")
    if legacy_lexical_rank is None:
        legacy_lexical_rank = chunk_data.get("lexical_rank")
    # PostgreSQL's adapter may use fts_rank internally, but it is not part of
    # the public retrieval contract.  Expose the stable bm25_score field
    # instead (below) and keep adapter naming out of API/tool payloads.
    metadata.pop("fts_rank", None)
    metadata.pop("lexical_rank", None)

    stored_chunk_index = metadata.get("chunk_index")
    if stored_chunk_index is None:
        stored_chunk_index = metadata.get("kb_chunk_index")
    if stored_chunk_index is None:
        stored_chunk_index = chunk_data.get("chunk_index")
    if stored_chunk_index is None:
        stored_chunk_index = metadata.get("chunk_number")
    # Legacy rows store the persisted index as chunk_number; keep that value
    # usable for the public chunk and citation contracts.
    canonical_chunk_index = explicit_chunk_index(stored_chunk_index)
    chunk_index = canonical_chunk_index if canonical_chunk_index is not None else 0

    source_file = metadata.get("source_file") or chunk_data.get("source_file") or ""
    resolved_kb_id = kb_id or metadata.get("kb_id") or chunk_data.get("kb_id")
    document_id = metadata.get("document_id") or chunk_data.get("document_id") or chunk_data.get("doc_id")
    citation_id = build_kb_chunk_locator(resolved_kb_id, chunk_data.get("id"), canonical_chunk_index)
    resolved_score_kind = score_kind or metadata.get("score_kind") or chunk_data.get("score_kind")
    if resolved_score_kind:
        metadata["score_kind"] = resolved_score_kind
    if "semantic_score" not in metadata and chunk_data.get("semantic_score") is not None:
        metadata["semantic_score"] = chunk_data["semantic_score"]
    if "bm25_score" not in metadata:
        bm25_score = chunk_data.get("bm25_score")
        if bm25_score is None:
            bm25_score = legacy_lexical_rank
        if bm25_score is None:
            bm25_score = adapter_fts_rank
        if bm25_score is not None:
            metadata["bm25_score"] = bm25_score
    if "rrf_score" not in metadata and chunk_data.get("rrf_score") is not None:
        metadata["rrf_score"] = chunk_data["rrf_score"]
    if resolved_kb_id:
        metadata["kb_id"] = resolved_kb_id
    if document_id:
        metadata["document_id"] = document_id
    if citation_id:
        metadata["citation_id"] = citation_id

    # Keep the public chunk shape closed.  Backend Documents carry internal
    # fields such as parent_doc_id and chunk_type; spreading those fields into
    # a response validated by KnowledgeBaseSearchDocumentResponse would make a
    # valid search fail with a response-model extra-field error.
    score = chunk_data.get("score")
    if score is None:
        score = metadata.get("score")
    if score is None and resolved_score_kind == "cosine_similarity":
        score = metadata.get("semantic_score")
    if score is None and resolved_score_kind == "bm25":
        score = metadata.get("bm25_score")
    if score is None and resolved_score_kind == "rrf":
        score = metadata.get("rrf_score")
    score_components = {"semantic_score": metadata["semantic_score"]} if "semantic_score" in metadata else {}
    if "bm25_score" in metadata:
        score_components["bm25_score"] = metadata["bm25_score"]
    if "rrf_score" in metadata:
        score_components["rrf_score"] = metadata["rrf_score"]
    source = None
    if resolved_kb_id and document_id:
        source = build_kb_document_locator(resolved_kb_id, str(document_id))

    document_metadata = {
        **metadata,
        "source_file": source_file,
        "document_id": document_id,
        "s3_key": metadata.get("s3_key") or chunk_data.get("s3_key"),
    }
    viewer_locator = None
    if (
        resolved_kb_id
        and document_id
        and document_viewer_is_addressable(
            document_metadata,
            default_source_type=default_source_type,
        )
    ):
        viewer_locator = build_knowledge_base_viewer_locator(str(resolved_kb_id), str(document_id))

    return {
        "id": chunk_data.get("id", ""),
        "content": content,
        "score": score,
        "score_kind": resolved_score_kind,
        **score_components,
        "metadata": metadata,
        "source_file": source_file,
        "chunk_index": int(chunk_index or 0),
        "char_count": len(content),
        "word_count": len(str(content).split()),
        **({"kb_id": str(resolved_kb_id)} if resolved_kb_id else {}),
        **({"document_id": str(document_id)} if document_id else {}),
        **({"citation_id": citation_id} if citation_id else {}),
        **({"source": source} if source else {}),
        **({"viewer_locator": viewer_locator} if viewer_locator else {}),
    }


def search_documents_payload(
    docs: list[Any],
    *,
    kb_id: str | None = None,
    score_kind: str | None = None,
    default_source_type: str | None = None,
) -> list[dict[str, Any]]:
    """
    Convert a list of backend `Document` objects (or dict-like) into the API's
    `documents` payload (a flattened list of UI-friendly chunks).
    """

    documents: list[dict[str, Any]] = []

    for doc in docs or []:
        chunk = document_to_chunk(
            doc,
            kb_id=kb_id,
            score_kind=score_kind,
            default_source_type=default_source_type,
        )
        documents.append(chunk)
    return documents
