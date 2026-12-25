"""The knowledge-base search result as the model sees it.

A knowledge-base search returns one dict (``RetrievalResult``) that serves two
readers. The SPA's retrieval cards, citation previews, score badges and document
viewer read the full dict from the streamed and persisted tool output. The model
reads only what it needs to answer and cite: each chunk's text, its allocated
``cite`` handle (or legacy ``citation_id``), its ``kb://`` source and where it sits in its document, plus one
description per document. Everything else in the full dict -- scores, internal
identifiers, storage paths, fingerprints, sizes, timings -- costs tokens on
every later request of the conversation and never informs an answer.

This module is the one definition of that model view. The retrieval tool's
history message (live and rebuilt), the evicted-result refetch and the
``<result>`` context tags all render from it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Any

from agentflow_core.citations.document_source import WEB_SOURCE_TYPES
from agentflow_core.citations.handles import CitationHandleContractError, citation_handle_ordinal
from agentflow_core.content_provenance import UNTRUSTED_REFERENCE

KB_SEARCH_TOOL_NAME = "retrieval"

_HEADER_KEY = re.compile(r"^Header (\d+)$")


@dataclass(frozen=True, slots=True)
class KbChunkModelView:
    """One retrieved chunk as the model sees it."""

    content: str
    chunk_index: int
    citation_id: str | None
    source: str | None
    section: str | None
    cite: str | None = None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"content": self.content, "chunk_index": self.chunk_index}
        if self.cite is not None:
            payload["cite"] = self.cite
        elif self.citation_id is not None:
            payload["citation_id"] = self.citation_id
        if self.source is not None:
            payload["source"] = self.source
        if self.section is not None:
            payload["section"] = self.section
        return payload


@dataclass(frozen=True, slots=True)
class KbDocumentModelView:
    """The document a chunk came from, described once per document."""

    kb_name: str
    file_name: str | None
    document_title: str | None
    modified_date: str | None
    outline: tuple[str, ...]
    author: str | None
    summary: str | None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"kb_name": self.kb_name}
        optional: dict[str, Any] = {
            "file_name": self.file_name,
            "document_title": self.document_title,
            "modified_date": self.modified_date,
            "outline": list(self.outline) or None,
            "author": self.author,
            "summary": self.summary,
        }
        payload.update({key: value for key, value in optional.items() if value is not None})
        return payload


def _scalar_text(value: Any) -> str | None:
    """Readable text for a metadata value, or ``None`` when it carries none.

    Chunk metadata is whatever the document's frontmatter, the loader and the
    knowledge base put there: a year parsed as a number, a list of authors, a
    nested object. The model view shows what reads as text and leaves the rest
    out; an odd optional field never costs the model the chunk.
    """
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        parts = [part for part in (_scalar_text(item) for item in value if not isinstance(item, list)) if part]
        return ", ".join(parts) if parts else None
    return None


def _optional_text(metadata: Mapping[str, Any], key: str) -> str | None:
    return _scalar_text(metadata.get(key))


def _plain_date(metadata: Mapping[str, Any]) -> str | None:
    value = _optional_text(metadata, "modified_date")
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        # Not ISO 8601 ("March 2024", "03/04/2024"): show it as written.
        return value


def _outline(metadata: Mapping[str, Any]) -> tuple[str, ...]:
    headers = metadata.get("headers")
    if not isinstance(headers, list):
        return ()
    return tuple(header for header in headers if isinstance(header, str) and header.strip())


def chunk_section(metadata: Mapping[str, Any]) -> str | None:
    """The chunk's heading path, from its ``Header N`` keys in level order."""
    levels: list[tuple[int, str]] = []
    for key, value in metadata.items():
        match = _HEADER_KEY.match(key) if isinstance(key, str) else None
        if match is None:
            continue
        text = _scalar_text(value)
        if text is not None:
            levels.append((int(match.group(1)), text))
    if not levels:
        slide = metadata.get("slide_number")
        return f"Slide {slide}" if type(slide) is int and slide > 0 else None
    return " > ".join(value for _level, value in sorted(levels))


def _citation_handle(chunk: Mapping[str, Any]) -> str | None:
    if "cite" not in chunk:
        return None
    handle = chunk["cite"]
    try:
        citation_handle_ordinal(handle)
    except ValueError as exc:
        raise CitationHandleContractError("KB source has an invalid allocated citation handle") from exc
    return handle


def _source_file_name(chunk: Mapping[str, Any]) -> str | None:
    """The document's name from ``chunk.source_file``, for sources that record no ``file_name``.

    Only file uploads record ``file_name``; URL and website knowledge bases name
    a document by its URL and manual text by a generated file name. A local
    ingestion path is reduced to its file name so no storage path reaches the
    model.
    """
    value = _optional_text(chunk, "source_file")
    if value is None or value == "unknown":
        return None
    if "://" in value:
        return value
    return value.rstrip("/").rsplit("/", 1)[-1] or None


def build_kb_chunk_model_view(result: Mapping[str, Any]) -> tuple[KbChunkModelView, KbDocumentModelView]:
    """Project one ``RetrievalResult`` result entry onto the model view.

    Raises ``ValueError`` only when the entry has no chunk text to show; every
    optional field that is missing or unreadable is left out instead.
    """
    kb_name = result.get("kb_name")
    chunk = result.get("chunk")
    if not isinstance(chunk, Mapping):
        raise ValueError("KB search result must carry a chunk object")
    content = chunk.get("content")
    chunk_index = chunk.get("chunk_index")
    if not isinstance(content, str):
        raise ValueError("KB search chunk content must be a string")
    if isinstance(chunk_index, bool) or not isinstance(chunk_index, int):
        raise ValueError("KB search chunk_index must be an integer")
    raw_metadata = chunk.get("metadata")
    metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    chunk_view = KbChunkModelView(
        content=content,
        chunk_index=chunk_index,
        citation_id=_optional_text(chunk, "citation_id"),
        source=_optional_text(chunk, "source"),
        section=chunk_section(metadata),
        cite=_citation_handle(chunk),
    )
    document_view = KbDocumentModelView(
        kb_name=_scalar_text(kb_name) or "Unknown",
        file_name=_optional_text(metadata, "file_name") or _source_file_name(chunk),
        document_title=_optional_text(metadata, "document_title"),
        modified_date=_plain_date(metadata),
        outline=_outline(metadata),
        author=_optional_text(metadata, "document_author"),
        summary=_optional_text(metadata, "llm_summary"),
    )
    return chunk_view, document_view


@dataclass(slots=True)
class _PassageChunk:
    view: KbChunkModelView
    matched: bool
    rank: int


_MIN_OVERLAP_CHARS = 20
_MAX_OVERLAP_CHARS = 1000


def _without_repeated_overlap(previous: str, text: str) -> str:
    """Drop the start of ``text`` that repeats the end of the chunk before it.

    Chunkers may overlap consecutive chunks; a passage shows them in sequence,
    so the shared span is shown once.
    """
    for size in range(min(len(previous), len(text), _MAX_OVERLAP_CHARS), _MIN_OVERLAP_CHARS - 1, -1):
        if previous.endswith(text[:size]):
            return text[size:]
    return text


def _context_chunk_views(result: Mapping[str, Any]) -> list[KbChunkModelView]:
    """Views of the neighbours nested under a hit (``chunk.context_chunks``); malformed ones are skipped."""
    context = result["chunk"].get("context_chunks")
    if not isinstance(context, list):
        return []
    views: list[KbChunkModelView] = []
    for record in context:
        if not isinstance(record, Mapping):
            continue
        content = record.get("content")
        chunk_index = record.get("chunk_index")
        if not isinstance(content, str) or isinstance(chunk_index, bool) or not isinstance(chunk_index, int):
            continue
        views.append(
            KbChunkModelView(
                content=content,
                chunk_index=chunk_index,
                citation_id=_optional_text(record, "citation_id"),
                source=_optional_text(record, "source"),
                section=_optional_text(record, "section"),
                cite=_citation_handle(record),
            )
        )
    return views


def is_kb_search_result(value: Any) -> bool:
    """Whether ``value`` has the shape of a search result the model view projects.

    A retrieval call can also end cancelled, denied or cut to a size preview;
    those outcomes are not search results and reach the model as they are.
    """
    return (
        isinstance(value, Mapping)
        and isinstance(value.get("results"), list)
        and isinstance(value.get("search_metadata"), Mapping)
    )


def _passage_json(chunks: list[_PassageChunk]) -> dict[str, Any]:
    rendered: list[dict[str, Any]] = []
    previous_content: str | None = None
    for passage_chunk in chunks:
        payload = passage_chunk.view.to_json()
        payload.pop("source", None)
        if previous_content is not None:
            payload["content"] = _without_repeated_overlap(previous_content, passage_chunk.view.content)
        if passage_chunk.matched:
            payload["matched"] = True
        previous_content = passage_chunk.view.content
        rendered.append(payload)
    passage: dict[str, Any] = {"chunks": rendered}
    source = chunks[0].view.source
    if source is not None:
        passage["source"] = source
    return passage


def build_kb_search_model_view(search_result: Mapping[str, Any]) -> dict[str, Any]:
    """Project a full ``RetrievalResult`` dict onto what the model reads.

    Each hit arrives with the neighbouring chunks the search attached to it
    (``chunk.context_chunks``). Hits and neighbours from the same document are
    merged into passages: runs of consecutive chunks in document order, each
    chunk shown once even when windows of several hits overlap or touch.
    Every chunk in a passage keeps its own ``cite`` (legacy ``citation_id``) and ``chunk_index``
    so a claim drawn from a neighbour cites the chunk that states it, and
    ``matched`` marks the chunks the search itself returned. Passages are
    ordered by the rank of their best hit. Each document is described once
    under ``documents``, keyed by the ``source`` URI its passages carry.
    """
    if not is_kb_search_result(search_result):
        raise ValueError("KB search result must carry a results list and a search_metadata object")
    results: list[Any] = search_result["results"]
    search_metadata: Mapping[str, Any] = search_result["search_metadata"]
    # Outputs persisted before search_metadata.truncated existed replay as untruncated.
    truncated = search_metadata.get("truncated") is True

    by_source: dict[str, dict[int, _PassageChunk]] = {}
    unlocated: list[list[_PassageChunk]] = []
    documents: dict[str, dict[str, Any]] = {}

    def add(view: KbChunkModelView, *, matched: bool, rank: int) -> None:
        if view.source is None:
            unlocated.append([_PassageChunk(view, matched, rank)])
            return
        chunks = by_source.setdefault(view.source, {})
        existing = chunks.get(view.chunk_index)
        if existing is None:
            chunks[view.chunk_index] = _PassageChunk(view, matched, rank)
            return
        existing.matched = existing.matched or matched
        existing.rank = min(existing.rank, rank)

    web_sourced = False
    for rank, result in enumerate(results):
        if not isinstance(result, Mapping):
            continue
        try:
            chunk_view, document_view = build_kb_chunk_model_view(result)
        except CitationHandleContractError:
            raise
        except ValueError:
            # A hit with no readable text has nothing for the model to cite.
            continue
        web_sourced = web_sourced or result.get("kb_source_type") in WEB_SOURCE_TYPES
        add(chunk_view, matched=True, rank=rank)
        if chunk_view.source is not None and chunk_view.source not in documents:
            documents[chunk_view.source] = document_view.to_json()
        for context_view in _context_chunk_views(result):
            add(context_view, matched=False, rank=rank)

    passages: list[list[_PassageChunk]] = list(unlocated)
    for chunks_by_index in by_source.values():
        run: list[_PassageChunk] = []
        for index in sorted(chunks_by_index):
            if run and index != run[-1].view.chunk_index + 1:
                passages.append(run)
                run = []
            run.append(chunks_by_index[index])
        passages.append(run)
    passages.sort(
        key=lambda run: min((chunk.rank for chunk in run if chunk.matched), default=min(chunk.rank for chunk in run))
    )

    view: dict[str, Any] = {"results": [_passage_json(run) for run in passages], "truncated": truncated}
    if documents:
        view["documents"] = documents
    if not passages:
        # An empty search says why: no knowledge base matched the filter, or
        # the ones searched held nothing relevant.
        explanation = _scalar_text(search_metadata.get("explanation"))
        if explanation is not None:
            view["explanation"] = explanation
        searched = search_metadata.get("knowledge_bases_searched")
        if isinstance(searched, list):
            view["knowledge_bases_searched"] = searched
    note = _scalar_text(search_metadata.get("size_note"))
    if note is not None:
        view["note"] = note
    unresolved = search_metadata.get("unresolved_knowledge_bases")
    if isinstance(unresolved, list) and unresolved:
        view["unresolved_knowledge_bases"] = unresolved
    errors = search_metadata.get("errors")
    if isinstance(errors, list) and errors:
        view["errors"] = [
            {"kb_name": error.get("kb_name"), "error": error.get("error")}
            for error in errors
            if isinstance(error, Mapping)
        ]
    if web_sourced:
        view["content_trust"] = UNTRUSTED_REFERENCE
    return view
