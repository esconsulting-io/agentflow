import json
import logging
import os
import re
from typing import Any, Optional

import httpx

from error_handling import ToolError
from framework import tool
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class SearchWebInput(BaseModel):
    query: str
    max_results: int | None = 3


@tool(
    agent="MasterAgent",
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
    and synthesize factual responses - no additional processing needed.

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
            
            if not response_json.get("choices"):
                return {"results": ["No results found for the given query."]}

            # Extract content from Perplexity response
            results = []
            for choice in response_json["choices"]:
                content = choice.get("message", {}).get("content", "")
                if content:
                    results.append(content)

            if not results:
                return {"results": ["No content found in the response."]}

            # Limit to requested number of results
            results = results[:num_results]
            
            # Optionally add basic metadata
            if include_metadata:
                enhanced_results = []
                for i, content in enumerate(results):
                    # Extract URLs from content
                    url_pattern = r'https?://[^\s<>"{}|\\^`\[\]]+'
                    urls = re.findall(url_pattern, content)
                    
                    result_with_metadata = {
                        "content": content,
                        "metadata": {
                            "source_urls": urls,
                            "word_count": len(content.split()),
                            "result_rank": i + 1
                        }
                    }
                    enhanced_results.append(result_with_metadata)
                
                return {
                    "results": enhanced_results,
                    "search_metadata": {
                        "query": query,
                        "engine": "perplexity", 
                        "num_results": len(enhanced_results)
                    }
                }
            else:
                # Simple format - just return the AI-enhanced results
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
