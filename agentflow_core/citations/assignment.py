"""Allocate handles once for the sources in an owned, freshly built search result."""

from collections.abc import Sequence
from typing import Any

from agentflow_core.citations.handles import Citation, build_kb_citation, build_web_citation
from agentflow_core.citations.kb_search_model_view import build_kb_chunk_model_view
from agentflow_core.citations.store import assign_citation_handles, citation_source_key


async def assign_kb_search_citations(result: dict[str, Any], *, conversation_id: str) -> None:
    sources: list[tuple[dict[str, Any], Citation]] = []
    for hit in result["results"]:
        _chunk, document = build_kb_chunk_model_view(hit)
        chunk = hit["chunk"]
        for source in [chunk, *chunk.get("context_chunks", [])]:
            if "citation_id" not in source:
                continue
            citation = build_kb_citation(
                citation_id=source["citation_id"],
                file=document.file_name,
                chunk_index=source["chunk_index"],
            )
            sources.append((source, citation))
    await _assign_sources(conversation_id, sources)


async def assign_web_search_citations(result: dict[str, Any], *, conversation_id: str) -> None:
    sources = [(source, build_web_citation(source["citation"])) for source in result["sources"]]
    await _assign_sources(conversation_id, sources)


async def assign_page_citations(pages: list[dict[str, Any]], *, conversation_id: str) -> None:
    sources = []
    for page in pages:
        if page["status"] == "ok" and page["text"]:
            citation = {"type": "web", "url": page.get("final_url", page["url"])}
            if page.get("title"):
                citation["title"] = page["title"]
            sources.append((page, build_web_citation(citation)))
    if sources:
        await _assign_sources(conversation_id, sources)


async def _assign_sources(conversation_id: str, sources: Sequence[tuple[dict[str, Any], Citation]]) -> None:
    handles = await assign_citation_handles(conversation_id, (citation for _source, citation in sources))
    for source, citation in sources:
        source["cite"] = handles[citation_source_key(citation)]
