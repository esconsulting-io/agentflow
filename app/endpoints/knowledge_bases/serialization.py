"""
Serialization helpers for Knowledge Base API responses.

The framework's `Document` model is rich and flexible; these helpers provide a
stable, frontend-friendly shape without duplicating conversion logic across endpoints.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app.endpoints.knowledge_bases.file_metadata import document_viewer_is_addressable


def _is_pydantic_model(obj: Any) -> bool:
    return hasattr(obj, "model_dump") and callable(obj.model_dump)


def document_to_chunk(
    doc: Any,
    *,
    kb_id: str | None = None,
    default_source_type: str | None = None,
) -> dict[str, Any]:
    """
    Convert a knowledge `Document` (or dict-like) into a UI-friendly "chunk" dict.

    Output shape intentionally matches the existing `/api/knowledge-bases/{id}/search`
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
    if not isinstance(metadata, dict):
        metadata = dict(metadata)
    # Strip internal-only fields (embedding is large and only used for MMR)
    metadata.pop("embedding", None)

    chunk_index = metadata.get("chunk_index")
    if chunk_index is None:
        chunk_index = metadata.get("kb_chunk_index")
    if chunk_index is None:
        chunk_index = chunk_data.get("chunk_index")
    if chunk_index is None:
        chunk_index = 0

    source_file = metadata.get("source_file") or chunk_data.get("source_file") or ""
    document_id = metadata.get("document_id") or chunk_data.get("document_id") or chunk_data.get("doc_id")

    # Preserve any extra top-level fields provided by the backend Document model,
    # but normalize the required UI fields.
    extras = {
        k: v
        for k, v in chunk_data.items()
        if k not in {"id", "content", "metadata", "source_file", "chunk_index", "char_count", "word_count", "score"}
    }
    score = chunk_data.get("score", metadata.get("score"))

    chunk = {
        "id": chunk_data.get("id", ""),
        "content": content,
        **extras,
        "score": score,
        "metadata": metadata,
        "source_file": source_file,
        "chunk_index": int(chunk_index or 0),
        "char_count": len(content),
        "word_count": len(str(content).split()),
    }
    document_metadata = {
        **metadata,
        "source_file": source_file,
        "document_id": document_id,
        "s3_key": metadata.get("s3_key") or chunk_data.get("s3_key"),
    }
    if (
        kb_id
        and document_id
        and document_viewer_is_addressable(
            document_metadata,
            default_source_type=default_source_type,
        )
    ):
        chunk["viewer_locator"] = {
            "source": "knowledge_base",
            "kb_id": str(kb_id),
            "document_id": str(document_id),
        }
    return chunk


def search_documents_payload(
    docs: list[Any],
    *,
    kb_id: str | None = None,
    default_source_type: str | None = None,
) -> list[dict[str, Any]]:
    """
    Convert a list of backend `Document` objects (or dict-like) into the API's
    `documents` payload (a flattened list of UI-friendly chunks).
    """

    documents: list[dict[str, Any]] = []

    for doc in docs or []:
        chunk = document_to_chunk(doc, kb_id=kb_id, default_source_type=default_source_type)
        documents.append(chunk)
    return documents
