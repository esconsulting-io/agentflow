"""Allocate handles once for the sources in an owned, freshly built search result."""

from typing import Any

from framework.citations.handles import Citation, build_kb_citation, build_web_citation
from framework.citations.store import assign_citation_handles, citation_source_key
from framework.knowledge.kb_search_model_view import build_kb_chunk_model_view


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
    handles = await assign_citation_handles(conversation_id, (citation for _source, citation in sources))
    for source, citation in sources:
        source["cite"] = handles[citation_source_key(citation)]


async def assign_web_search_citations(result: dict[str, Any], *, conversation_id: str) -> None:
    sources = [(source, build_web_citation(source["citation"])) for source in result["sources"]]
    handles = await assign_citation_handles(conversation_id, (citation for _source, citation in sources))
    for source, citation in sources:
        source["cite"] = handles[citation_source_key(citation)]
