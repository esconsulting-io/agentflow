from collections.abc import AsyncGenerator
from typing import Any

import httpx

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from framework.tools.progress import ToolProgress

logger = get_logger()

MAX_SEARCH_WEB_RESULTS = 10


def _clamp_int(value: Any, *, minimum: int, maximum: int, default: int) -> int:
    """Coerce an LLM-supplied bounded knob into an inclusive range.

    A non-coercible or boolean argument falls back to ``default`` rather
    than erroring; an integer outside the range is clamped to the nearest
    bound.
    """
    if isinstance(value, bool):
        parsed = default
    else:
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            parsed = default
    return max(minimum, min(parsed, maximum))


@tool(
    agent=[MAIN_AGENT_NAME, "ResearchAgent", "JediAgent", "AtScaleAgent"],
    label="Search Web",
    icon="perplexity",
    tags=["web", "search", "internet", "perplexity", "ai-enhanced"],
    group="Web & Search",
    source_type="web",
    show_in_panel=False,
    evictable=True,
)
async def search_web(
    query: str,
    num_results: int = 3,
    include_metadata: bool = True,
) -> AsyncGenerator[dict[str, Any] | ToolProgress, None]:
    """
    Search the web using Perplexity AI for intelligent, research-focused results.

    Perplexity uses LLMs to understand queries, rank results by relevance, filter quality sources,
    and synthesize factual responses. Returns both an AI-generated synthesis and individual sources.

    Args:
        query: The search query.
        num_results: Max results to return. Includes AI synthesis + individual sources.
        include_metadata: Include source metadata and result classification.

    Returns:
        Progress updates followed by the final web search result.
    """
    num_results = _clamp_int(num_results, minimum=1, maximum=MAX_SEARCH_WEB_RESULTS, default=3)
    yield ToolProgress(
        phase="requesting",
        query=query,
        engine="perplexity",
        status="Searching the web",
    )
    result = await search_web_text(query=query, num_results=num_results, include_metadata=include_metadata)
    search_metadata = result.get("search_metadata") if isinstance(result, dict) else None
    if isinstance(search_metadata, dict):
        yield ToolProgress(
            phase="received_results",
            query=query,
            engine=search_metadata.get("engine", "perplexity"),
            result_count=search_metadata.get("num_results", 0),
            total_sources=search_metadata.get("total_sources", 0),
            has_ai_synthesis=bool(search_metadata.get("has_ai_synthesis")),
            status="Formatting web results",
        )
    yield {"type": "search_web_result", **result}


async def search_web_text(query: str, num_results: int = 3, include_metadata: bool = True) -> dict[str, Any]:
    """Public coroutine helper that returns the search payload directly.

    The ``@tool``-decorated ``search_web`` is an async generator (it yields
    ToolProgress + the final result), which is awkward to consume from
    non-tool call sites. Other framework services (the brand autofill
    web-context grounding step in particular) need just the result dict
    — they call this helper instead of synthesizing the generator
    consumption boilerplate around the tool entrypoint.
    """
    num_results = _clamp_int(num_results, minimum=1, maximum=MAX_SEARCH_WEB_RESULTS, default=3)
    api_key = await resolve_external_api_key("perplexity")
    if not api_key:
        raise ValueError("PERPLEXITY_API_KEY not found in environment variables")

    logger.info(f"Making request to Perplexity API with query: {query}")
    async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=10.0)) as client:
        try:
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            payload = {
                "model": "sonar-pro",
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a search assistant. Provide factual, concise information from the web.",
                    },
                    {"role": "user", "content": query},
                ],
            }

            response = await client.post(
                "https://api.perplexity.ai/chat/completions",
                headers=headers,
                json=payload,
            )

            if response.status_code != 200:
                try:
                    error_detail = response.json()
                except (ValueError, httpx.DecodingError):
                    error_detail = response.text
                raise Exception(f"Perplexity API error (status {response.status_code}): {error_detail}")

            response_json = response.json()
            if not isinstance(response_json, dict):
                raise ValueError("Perplexity API returned a non-object response")

            # Get the main AI synthesis for context
            ai_synthesis = ""
            choices = response_json.get("choices")
            if isinstance(choices, list) and choices:
                first_choice = choices[0] if isinstance(choices[0], dict) else {}
                message = first_choice.get("message") if isinstance(first_choice.get("message"), dict) else {}
                message_content = message.get("content", "")
                ai_synthesis = message_content if isinstance(message_content, str) else ""

            # Get individual search results that Perplexity found
            raw_search_results = response_json.get("search_results")
            search_results = raw_search_results if isinstance(raw_search_results, list) else []
            source_results = [result for result in search_results if isinstance(result, dict)]
            raw_citations = response_json.get("citations")
            citations = (
                [citation for citation in raw_citations if isinstance(citation, str)]
                if isinstance(raw_citations, list)
                else []
            )

            if not source_results and not ai_synthesis:
                return {"results": ["No results found for the given query."]}

            result_items: list[dict[str, Any]] = []

            # FIRST: Include the AI synthesis as the primary result (Perplexity's main value)
            if ai_synthesis:
                content = f"**AI Research Overview**\n\n{ai_synthesis}"
                result_items.append(
                    {
                        "content": content,
                        "metadata": _synthesis_metadata(
                            content,
                            citations=citations,
                            source_count=len(source_results),
                            rank=0,
                        ),
                    }
                )

            # SECOND: Add individual search results that Perplexity found
            if source_results:
                for result in source_results:
                    if len(result_items) >= num_results:
                        break
                    content = _format_source_result(result)
                    if not content:
                        continue

                    result_items.append(
                        {
                            "content": content,
                            "metadata": _individual_source_metadata(
                                content,
                                source=result,
                                rank=len(result_items),
                            ),
                        }
                    )

            # FALLBACK: If no search_results but we have AI synthesis, try to split it
            elif ai_synthesis and not source_results:
                # We already added the full synthesis above, so add any clear sections if available
                paragraphs = [p.strip() for p in ai_synthesis.split("\n\n") if p.strip() and len(p) > 100]

                if len(paragraphs) > 1 and len(paragraphs) <= num_results:
                    # Replace the full synthesis with sectioned AI results.
                    result_items = []
                    for i, paragraph in enumerate(paragraphs[:num_results]):
                        content = f"**AI Research Overview - Section {i + 1}**\n\n{paragraph}"
                        result_items.append(
                            {
                                "content": content,
                                "metadata": _synthesis_metadata(
                                    content,
                                    citations=citations,
                                    source_count=len(source_results),
                                    rank=i,
                                    title=f"Perplexity AI Research Overview - Section {i + 1}",
                                ),
                            }
                        )

            if not result_items:
                return {"results": ["No content found in the response."]}

            # Limit to requested number of results
            result_items = result_items[:num_results]

            # Optionally add basic metadata
            if include_metadata:
                return {
                    "results": [{"content": item["content"], "metadata": item["metadata"]} for item in result_items],
                    "search_metadata": {
                        "query": query,
                        "engine": "perplexity",
                        "num_results": len(result_items),
                        "has_ai_synthesis": bool(ai_synthesis),
                        "individual_sources": len(source_results),
                        "total_sources": len(source_results),
                        "ai_synthesis_available": bool(ai_synthesis),
                        "citations": citations,
                    },
                }
            else:
                # Simple format - return the individual results
                return {"results": [item["content"] for item in result_items]}

        except httpx.HTTPError as e:
            logger.error(f"HTTP error occurred: {str(e)}")
            raise Exception(f"HTTP error occurred: {str(e)}") from e
        except Exception as e:
            logger.error(f"Error searching web: {str(e)}")
            raise Exception(f"Error searching web: {str(e)}") from e


def _ordered_urls(values: Any) -> list[str]:
    """Return unique http(s) URLs from a scalar or iterable, preserving order."""
    raw_values = values if isinstance(values, (list, tuple, set)) else [values]
    urls: list[str] = []
    seen: set[str] = set()
    for value in raw_values:
        if not isinstance(value, str):
            continue
        candidate = value.strip()
        if not candidate.startswith(("http://", "https://")) or candidate in seen:
            continue
        seen.add(candidate)
        urls.append(candidate)
    return urls


def _synthesis_metadata(
    content: str,
    *,
    citations: list[str],
    source_count: int,
    rank: int,
    title: str = "Perplexity AI Research Overview",
) -> dict[str, Any]:
    source_urls = _ordered_urls(citations)
    metadata = {
        "source_type": "ai_synthesis",
        "source_title": title,
        "source_date": "",
        "word_count": len(content.split()),
        "result_rank": rank,
        "is_ai_generated": True,
        "synthesis_sources": source_count,
        "citations": citations,
        "source_urls": source_urls,
    }
    if source_urls:
        metadata["source_url"] = source_urls[0]
    return metadata


def _format_source_result(source: dict[str, Any]) -> str:
    title = _field_text(source, "title")
    url = _field_text(source, "url")
    snippet = _field_text(source, "snippet")
    date = _field_text(source, "date")

    parts = []
    if title:
        parts.append(f"**{title}**")
    if snippet:
        parts.append(snippet)
    if not parts and not url and not date:
        return ""

    content = "\n\n".join(parts)
    if url:
        content = f"{content}\n\nSource: {url}" if content else f"Source: {url}"
    if date:
        content += f"\nDate: {date}"
    return content


def _individual_source_metadata(content: str, *, source: dict[str, Any], rank: int) -> dict[str, Any]:
    source_url = _field_text(source, "url")
    return {
        "source_type": "individual_source",
        "source_url": source_url,
        "source_urls": _ordered_urls([source_url]),
        "source_title": _field_text(source, "title"),
        "source_date": _field_text(source, "date"),
        "word_count": len(content.split()),
        "result_rank": rank,
        "is_ai_generated": False,
        "search_result": source,
    }


def _field_text(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""
