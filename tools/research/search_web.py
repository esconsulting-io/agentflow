from collections.abc import AsyncGenerator
from typing import Any

import httpx

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from framework.tools.progress import ToolProgress

logger = get_logger()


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
    api_key = await resolve_external_api_key("perplexity")
    if not api_key:
        raise ValueError("PERPLEXITY_API_KEY not found in environment variables")

    logger.info(f"Making request to Perplexity API with query: {query}")
    async with httpx.AsyncClient(timeout=180.0) as client:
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

            # Get the main AI synthesis for context
            ai_synthesis = ""
            if response_json.get("choices"):
                ai_synthesis = response_json["choices"][0].get("message", {}).get("content", "")

            # Get individual search results that Perplexity found
            search_results = response_json.get("search_results", [])
            citations = response_json.get("citations", [])

            if not search_results and not ai_synthesis:
                return {"results": ["No results found for the given query."]}

            # Create separate results from individual sources
            results = []

            # FIRST: Include the AI synthesis as the primary result (Perplexity's main value)
            if ai_synthesis:
                results.append(f"**AI Research Overview**\n\n{ai_synthesis}")

            # SECOND: Add individual search results that Perplexity found
            if search_results:
                for _i, result in enumerate(search_results[: num_results - 1 if ai_synthesis else num_results]):
                    # Extract key information from each search result
                    title = result.get("title", "")
                    url = result.get("url", "")
                    snippet = result.get("snippet", "")
                    date = result.get("date", "")

                    # Create a formatted result for this source
                    formatted_result = f"**{title}**\n\n{snippet}"
                    if url:
                        formatted_result += f"\n\nSource: {url}"
                    if date:
                        formatted_result += f"\nDate: {date}"

                    results.append(formatted_result)

            # FALLBACK: If no search_results but we have AI synthesis, try to split it
            elif ai_synthesis and not search_results:
                # We already added the full synthesis above, so add any clear sections if available
                paragraphs = [p.strip() for p in ai_synthesis.split("\n\n") if p.strip() and len(p) > 100]

                if len(paragraphs) > 1 and len(paragraphs) <= num_results:
                    # Replace the full synthesis with sectioned parts
                    results = [
                        f"**AI Research Overview - Section {i + 1}**\n\n{p}"
                        for i, p in enumerate(paragraphs[:num_results])
                    ]

            if not results:
                return {"results": ["No content found in the response."]}

            # Limit to requested number of results
            results = results[:num_results]

            # Optionally add basic metadata
            if include_metadata:
                enhanced_results = []
                for i, content in enumerate(results):
                    # First result is AI synthesis, rest are individual sources
                    if i == 0 and ai_synthesis and content.startswith("**AI Research Overview**"):
                        # AI synthesis metadata
                        synthesis_metadata = {
                            "source_type": "ai_synthesis",
                            "source_title": "Perplexity AI Research Overview",
                            "source_date": "",
                            "word_count": len(content.split()),
                            "result_rank": 0,
                            "is_ai_generated": True,
                            "synthesis_sources": len(search_results),
                            "citations": citations,
                        }
                        if citations:
                            synthesis_metadata["source_url"] = citations[0]
                        result_with_metadata = {
                            "content": content,
                            "metadata": synthesis_metadata,
                        }
                    else:
                        # Individual source metadata
                        # Adjust index for search_results (account for AI synthesis being first)
                        search_index = i - 1 if ai_synthesis and len(results) > 1 else i
                        corresponding_search_result = (
                            search_results[search_index] if search_index < len(search_results) else {}
                        )

                        result_with_metadata = {
                            "content": content,
                            "metadata": {
                                "source_type": "individual_source",
                                "source_url": corresponding_search_result.get("url", ""),
                                "source_title": corresponding_search_result.get("title", ""),
                                "source_date": corresponding_search_result.get("date", ""),
                                "word_count": len(content.split()),
                                "result_rank": i,
                                "is_ai_generated": False,
                                "search_result": corresponding_search_result,
                            },
                        }
                    enhanced_results.append(result_with_metadata)

                return {
                    "results": enhanced_results,
                    "search_metadata": {
                        "query": query,
                        "engine": "perplexity",
                        "num_results": len(enhanced_results),
                        "has_ai_synthesis": bool(ai_synthesis),
                        "individual_sources": len(search_results),
                        "total_sources": len(search_results),
                        "ai_synthesis_available": bool(ai_synthesis),
                        "citations": citations,
                    },
                }
            else:
                # Simple format - return the individual results
                return {"results": results}

        except httpx.HTTPError as e:
            logger.error(f"HTTP error occurred: {str(e)}")
            raise Exception(f"HTTP error occurred: {str(e)}") from e
        except Exception as e:
            logger.error(f"Error searching web: {str(e)}")
            raise Exception(f"Error searching web: {str(e)}") from e
