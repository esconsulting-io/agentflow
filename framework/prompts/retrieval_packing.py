"""
Agent retrieval packing utilities.

This module centralizes how we turn:
- KB search results (from `tools.internal.retrieval.search_knowledge_bases`)
- Uploaded file attachments (from `framework.attachments`)
into a compact, deterministic prompt context block.

Goals:
- Single source of truth (avoid duplicated template logic in endpoints)
- Deterministic output ordering
- Token/char minimization with sane caps
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from framework.prompts.formatters import format_documents, format_file_documents


@dataclass(frozen=True)
class PackedRetrievalContext:
    message: str
    kb_sources: list[str]
    kb_results_total: int
    kb_results_included: int
    file_count: int


def _safe_str(value: Any) -> str:
    try:
        return "" if value is None else str(value)
    except Exception:
        return ""


def _build_kb_docs_for_formatters(
    kb_results: dict[str, Any],
    *,
    max_docs: int,
) -> tuple[list[dict[str, Any]], list[str], int]:
    """
    Convert KB search response into the small dict shape expected by `format_documents`.

    Returns:
      (docs_for_formatter, kb_sources, total_results)
    """
    results = (kb_results or {}).get("results") or []
    total = int((kb_results or {}).get("total_results") or 0)

    docs: list[dict[str, Any]] = []
    sources: list[str] = []
    seen_sources: set[str] = set()

    # Results should already be ordered by score; keep that order but cap.
    for r in results[:max_docs]:
        if not isinstance(r, dict):
            continue
        chunk = r.get("chunk") or {}
        if not isinstance(chunk, dict):
            continue
        kb_name = _safe_str(r.get("kb_name") or "Unknown")
        if kb_name not in seen_sources:
            seen_sources.add(kb_name)
            sources.append(kb_name)

        docs.append(
            {
                "content": _safe_str(chunk.get("content")),
                "source": f"{kb_name}: {_safe_str(chunk.get('source_file') or 'unknown')}",
                "source_file": chunk.get("source_file"),
                "chunk_index": chunk.get("chunk_index"),
            }
        )

    return docs, sources, total


def pack_retrieval_context(
    *,
    user_message: str,
    kb_results: dict[str, Any] | None = None,
    file_contents: list[dict[str, Any]] | None = None,
    # Sizing knobs (char-based; final token validation still happens at the call-site)
    max_kb_docs: int = 5,
    kb_preview_chars: int = 240,
    file_preview_chars: int = 240,
) -> PackedRetrievalContext:
    """
    Build the final agent input string including KB and/or attachment context.

    This intentionally produces the same high-level tags used by existing tests:
    - <knowledge_base_context>
    - <combined_context>
    - "Uploaded Documents"
    """

    file_contents = file_contents or []
    kb_results = kb_results or {}

    kb_docs, kb_sources, kb_total = _build_kb_docs_for_formatters(
        kb_results, max_docs=max_kb_docs
    )

    has_kb = bool(kb_docs) and kb_total > 0
    has_files = bool(file_contents)

    if not has_kb and not has_files:
        return PackedRetrievalContext(
            message=user_message,
            kb_sources=[],
            kb_results_total=0,
            kb_results_included=0,
            file_count=0,
        )

    kb_block = ""
    if has_kb:
        formatted_kb = format_documents(kb_docs, max_preview=kb_preview_chars)
        kb_block = (
            "<knowledge_base_context>\n"
            f'**Knowledge** (sources={len(kb_sources)}, results={kb_total}):\n'
            f"{formatted_kb}\n"
            "</knowledge_base_context>"
        )

    file_block = ""
    if has_files:
        formatted_files = format_file_documents(file_contents, max_preview=file_preview_chars)
        file_block = (
            f'<uploaded_documents count="{len(file_contents)}">\n'
            "**Uploaded Documents**:\n"
            f"{formatted_files}\n"
            "</uploaded_documents>"
        )

    cite_guidance = (
        'Guidance: Cite sources using <cite file="<source_file>" chunk_index="<chunk_index>">[n]</cite>.'
    )

    if has_kb and has_files:
        combined = (
            "<combined_context>\n"
            f"{kb_block}\n\n"
            f"{file_block}\n\n"
            "<user_query>\n"
            f"{user_message}\n"
            "</user_query>\n\n"
            f"{cite_guidance}\n"
            "</combined_context>"
        )
        return PackedRetrievalContext(
            message=combined,
            kb_sources=kb_sources,
            kb_results_total=kb_total,
            kb_results_included=len(kb_docs),
            file_count=len(file_contents),
        )

    if has_kb:
        msg = f"{kb_block}\n\n{cite_guidance}\n\n{user_message}"
        return PackedRetrievalContext(
            message=msg,
            kb_sources=kb_sources,
            kb_results_total=kb_total,
            kb_results_included=len(kb_docs),
            file_count=len(file_contents),
        )

    # files only
    msg = f"{file_block}\n\n{user_message}"
    return PackedRetrievalContext(
        message=msg,
        kb_sources=[],
        kb_results_total=0,
        kb_results_included=0,
        file_count=len(file_contents),
    )


__all__ = ["PackedRetrievalContext", "pack_retrieval_context"]


