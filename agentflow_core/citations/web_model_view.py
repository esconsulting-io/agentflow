"""Pure model projection; canonical web citations remain in raw stored tool output."""

from collections.abc import Mapping
from typing import Any

from agentflow_core.citations.handles import build_web_citation, citation_handle_ordinal


def build_web_search_model_view(result: Mapping[str, Any]) -> dict[str, Any]:
    sources: list[Any] = []
    for source in result["sources"]:
        if not isinstance(source, Mapping) or "cite" not in source:
            sources.append(source)
            continue
        citation_handle_ordinal(source["cite"])
        citation = build_web_citation(source["citation"])
        projected = {key: value for key, value in source.items() if key != "citation"}
        if citation.title is not None:
            projected["title"] = citation.title
        if citation.description is not None:
            projected["description"] = citation.description
        sources.append(projected)
    return {**result, "sources": sources}
