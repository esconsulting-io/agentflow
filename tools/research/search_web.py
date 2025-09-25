import os
from typing import Any

import httpx
from pydantic import BaseModel

from config.error_handling import ToolError
from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class SearchWebInput(BaseModel):
    query: str
    max_results: int | None = 3


@tool(
    agent=MASTER_AGENT_NAME,
    icon="perplexity",
    tags=["web", "search", "internet", "perplexity", "ai-enhanced"],
    group="Web & Search",
)
async def search_web(
    query: str,
    num_results: int = 3,
    include_metadata: bool = False,
) -> dict[str, Any]:
    """
    Search the web using Perplexity AI for intelligent, research-focused results.

    Perplexity uses LLMs to understand queries, rank results by relevance, filter quality sources,
    and synthesize factual responses. Returns both an AI-generated synthesis and individual sources.

    Args:
        query: The search query
        num_results: Maximum number of results to return (default: 3, includes AI synthesis + sources)
        include_metadata: Include detailed source metadata and result classification

    Returns:
        dict: Search results containing:
            - First result: AI synthesis/overview (Perplexity's intelligent analysis)
            - Additional results: Individual source excerpts with attribution
            - Optional metadata: Source classification, URLs, dates, confidence scores
    """
    api_key = os.getenv("PERPLEXITY_API_KEY")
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
                except:
                    error_detail = response.text
                raise Exception(
                    f"Perplexity API error (status {response.status_code}): {error_detail}"
                )

            response_json = response.json()

            # Get the main AI synthesis for context
            ai_synthesis = ""
            if response_json.get("choices"):
                ai_synthesis = (
                    response_json["choices"][0].get("message", {}).get("content", "")
                )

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
                for i, result in enumerate(
                    search_results[: num_results - 1 if ai_synthesis else num_results]
                ):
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
                paragraphs = [
                    p.strip()
                    for p in ai_synthesis.split("\n\n")
                    if p.strip() and len(p) > 100
                ]

                if len(paragraphs) > 1 and len(paragraphs) <= num_results:
                    # Replace the full synthesis with sectioned parts
                    results = [
                        f"**AI Research Overview - Section {i+1}**\n\n{p}"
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
                    if (
                        i == 0
                        and ai_synthesis
                        and content.startswith("**AI Research Overview**")
                    ):
                        # AI synthesis metadata
                        result_with_metadata = {
                            "content": content,
                            "metadata": {
                                "source_type": "ai_synthesis",
                                "source_url": "",
                                "source_title": "Perplexity AI Research Overview",
                                "source_date": "",
                                "word_count": len(content.split()),
                                "result_rank": 0,  # Special rank for AI synthesis
                                "is_ai_generated": True,
                                "synthesis_sources": len(search_results),
                            },
                        }
                    else:
                        # Individual source metadata
                        # Adjust index for search_results (account for AI synthesis being first)
                        search_index = i - 1 if ai_synthesis and len(results) > 1 else i
                        corresponding_search_result = (
                            search_results[search_index]
                            if search_index < len(search_results)
                            else {}
                        )

                        result_with_metadata = {
                            "content": content,
                            "metadata": {
                                "source_type": "individual_source",
                                "source_url": corresponding_search_result.get(
                                    "url", ""
                                ),
                                "source_title": corresponding_search_result.get(
                                    "title", ""
                                ),
                                "source_date": corresponding_search_result.get(
                                    "date", ""
                                ),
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
            raise Exception(f"HTTP error occurred: {str(e)}")
        except Exception as e:
            logger.error(f"Error searching web: {str(e)}")
            raise Exception(f"Error searching web: {str(e)}")


def create_tool_error(
    error_type: str, message: str, inputs: dict[str, Any], is_retryable: bool
) -> ToolError:
    return ToolError(
        tool_name="search_web",
        error_type=error_type,
        message=message,
        inputs=inputs,
        is_retryable=is_retryable,
    )
