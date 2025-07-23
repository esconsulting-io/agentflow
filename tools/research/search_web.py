import json
import os
import re
from typing import Any
import httpx
from pydantic import BaseModel

from config.error_handling import ToolError
from framework import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class SearchWebInput(BaseModel):
    query: str
    max_results: int | None = 3


@tool(
    agent="MasterAgent",
    icon="globe",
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
    and synthesize factual responses.

    Args:
        query: The search query
        num_results: Maximum number of results to return (default: 3)
        include_metadata: Include basic source metadata (URLs, word count, etc.)

    Returns:
        dict: Search results with AI-enhanced relevance and quality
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
            
            # If we have search_results, use them to create individual entries
            if search_results:
                for i, result in enumerate(search_results[:num_results]):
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
            
            # If no search_results but we have AI synthesis, split it or use as single result
            elif ai_synthesis:
                # Try to split the AI synthesis into logical sections
                # Look for numbered lists, bullet points, or clear paragraph breaks
                paragraphs = [p.strip() for p in ai_synthesis.split('\n\n') if p.strip()]
                
                if len(paragraphs) > 1 and len(paragraphs) <= num_results * 2:
                    # Use paragraphs as separate results if reasonable number
                    results = paragraphs[:num_results]
                else:
                    # Use the full synthesis as a single result
                    results = [ai_synthesis]

            if not results:
                return {"results": ["No content found in the response."]}

            # Limit to requested number of results
            results = results[:num_results]
            
            # Optionally add basic metadata
            if include_metadata:
                enhanced_results = []
                for i, content in enumerate(results):
                    # Get corresponding search result if available
                    corresponding_search_result = search_results[i] if i < len(search_results) else {}
                    
                    result_with_metadata = {
                        "content": content,
                        "metadata": {
                            "source_url": corresponding_search_result.get("url", ""),
                            "source_title": corresponding_search_result.get("title", ""),
                            "source_date": corresponding_search_result.get("date", ""),
                            "word_count": len(content.split()),
                            "result_rank": i + 1,
                            "search_result": corresponding_search_result
                        }
                    }
                    enhanced_results.append(result_with_metadata)
                
                return {
                    "results": enhanced_results,
                    "search_metadata": {
                        "query": query,
                        "engine": "perplexity", 
                        "num_results": len(enhanced_results),
                        "total_sources": len(search_results),
                        "ai_synthesis_available": bool(ai_synthesis),
                        "citations": citations
                    }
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
