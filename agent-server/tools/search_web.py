import os
import asyncio
import logging
from typing import Optional
from pydantic import BaseModel
import httpx
import json
from tools import tool

logger = logging.getLogger(__name__)

class SearchWebInput(BaseModel):
    query: str
    max_results: Optional[int] = 3

@tool(tags=["search", "web", "information"], group="Search")
async def search_web(query: str, max_results: int = 3) -> dict:
    """
    Search the web for real-time information using Perplexity's API.
    
    Args:
        query: The search query to find information about
        max_results: Maximum number of results to return (default: 3)
        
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
            return {"results": results[:max_results]}
            
        except httpx.HTTPError as e:
            logger.error(f"HTTP error occurred: {str(e)}")
            raise Exception(f"HTTP error occurred: {str(e)}")
        except Exception as e:
            logger.error(f"Error searching web: {str(e)}")
            raise Exception(f"Error searching web: {str(e)}") 