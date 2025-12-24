"""
Serialization helpers for Knowledge Base API responses.

The framework's `Document` model is rich and flexible; these helpers provide a
stable, frontend-friendly shape without duplicating conversion logic across endpoints.
"""

from __future__ import annotations

from typing import Any, Mapping


def _is_pydantic_model(obj: Any) -> bool:
    return hasattr(obj, "model_dump") and callable(getattr(obj, "model_dump"))


def document_to_chunk(doc: Any) -> dict[str, Any]:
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

    chunk_index = metadata.get("chunk_index")
    if chunk_index is None:
        chunk_index = metadata.get("kb_chunk_index")
    if chunk_index is None:
        chunk_index = chunk_data.get("chunk_index")
    if chunk_index is None:
        chunk_index = 0

    source_file = metadata.get("source_file") or chunk_data.get("source_file") or ""

    # Preserve any extra top-level fields provided by the backend Document model,
    # but normalize the required UI fields.
    extras = {
        k: v
        for k, v in chunk_data.items()
        if k not in {"id", "content", "metadata", "source_file", "chunk_index", "char_count", "word_count"}
    }

    return {
        "id": chunk_data.get("id", ""),
        "content": content,
        **extras,
        "metadata": metadata,
        "source_file": source_file,
        "chunk_index": int(chunk_index or 0),
        "char_count": len(content),
        "word_count": len(str(content).split()),
    }


def search_documents_payload(docs: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Return both:
    - `documents`: flattened chunks list
    - `results`: legacy wrapper list: [{chunk, score}]
    """

    documents: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []

    for doc in docs or []:
        chunk = document_to_chunk(doc)
        score = 0.0
        md = chunk.get("metadata") or {}
        if isinstance(md, dict) and md.get("score") is not None:
            try:
                score = float(md["score"])
            except Exception:
                score = 0.0
        results.append({"chunk": chunk, "score": score})
        documents.append(chunk)

    return documents, results


