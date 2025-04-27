import os
import asyncio
import logging
from typing import Optional, Dict, Any
from pydantic import BaseModel, Field
import httpx
import json
import aiohttp
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin

# Import the specific agent instance and the new decorator
from core import master_agent
from framework import tool
from error_handling import ToolError

logger = logging.getLogger(__name__)

class SearchWebInput(BaseModel):
    query: str
    max_results: Optional[int] = 3

@tool(
    agent=master_agent,
    name="search_web", 
    description="Search the web using DuckDuckGo or Brave Search and optionally scrape content from a result URL.",
    tags=["web", "search", "internet", "duckduckgo", "brave", "scrape"], 
    group="Web & Search"
)
async def search_web(
    query: str, 
    engine: str = "duckduckgo", 
    num_results: int = 3, 
    scrape_url: Optional[str] = None
) -> Dict[str, Any]:
    """
    Performs a web search using DuckDuckGo or Brave Search API and optionally scrapes content.
    
    Args:
        query: The search query to find information about
        engine: The search engine to use (default: "duckduckgo")
        num_results: Maximum number of results to return (default: 3)
        scrape_url: Optional URL to scrape content from
        
    Returns:
        dict: Search results
    """
    api_key = os.getenv("PERPLEXITY_API_KEY")
    if not api_key:
        raise ValueError("PERPLEXITY_API_KEY not found in environment variables")

    logger.info(f"Making request to Perplexity API with query: {query}")
    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json"
            }
            payload = {
                "model": "sonar-pro",
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a search assistant. Provide factual, concise information from the web."
                    },
                    {
                        "role": "user",
                        "content": query
                    }
                ]
            }
            
            logger.debug(f"Request headers: {headers}")
            logger.debug(f"Request payload: {payload}")
            
            response = await client.post(
                "https://api.perplexity.ai/chat/completions",
                headers=headers,
                json=payload
            )
            
            logger.debug(f"Response status: {response.status_code}")
            logger.debug(f"Response headers: {dict(response.headers)}")
            
            try:
                response_json = response.json()
                logger.debug(f"Response JSON: {json.dumps(response_json, indent=2)}")
            except json.JSONDecodeError:
                logger.error(f"Failed to parse response as JSON: {response.text}")
                raise Exception(f"Invalid JSON response from Perplexity API: {response.text}")
            
            if response.status_code != 200:
                error_detail = json.dumps(response_json, indent=2) if response_json else response.text
                raise Exception(f"Perplexity API error (status {response.status_code}): {error_detail}")
            
            if not response_json.get("choices"):
                return {"results": ["No results found for the given query."]}
            
            # Extract the content and citations
            results = []
            for choice in response_json["choices"]:
                content = choice.get("message", {}).get("content", "")
                if content:
                    results.append(content)
            
            if not results:
                return {"results": ["No content found in the response."]}
            
            logger.info(f"Successfully retrieved {len(results)} results")
            return {"results": results[:num_results]}
            
        except httpx.HTTPError as e:
            logger.error(f"HTTP error occurred: {str(e)}")
            raise Exception(f"HTTP error occurred: {str(e)}")
        except Exception as e:
            logger.error(f"Error searching web: {str(e)}")
            raise Exception(f"Error searching web: {str(e)}")

def create_tool_error(error_type: str, message: str, inputs: Dict[str, Any], is_retryable: bool) -> ToolError:
    return ToolError(tool_name="search_web", error_type=error_type, message=message, inputs=inputs, is_retryable=is_retryable) 