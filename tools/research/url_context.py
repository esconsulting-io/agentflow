"""
Fetch and extract main textual content from a list of URLs.

Uses Trafilatura for content extraction — strips boilerplate, ads, navigation,
hidden SEO spam, and other non-article content. favor_precision mode aggressively
filters low-quality text to keep the LLM context clean.
"""

import asyncio
from collections.abc import Coroutine
from typing import Any

import httpx
import trafilatura

from config.settings import MAIN_AGENT_NAME
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

DEFAULT_TIMEOUT = 10
MAX_CONTENT_LENGTH = 15000


async def _fetch_and_parse(client: httpx.AsyncClient, url: str) -> str:
    """Fetch a URL and extract main article content via Trafilatura."""
    try:
        response = await client.get(url, follow_redirects=True, timeout=DEFAULT_TIMEOUT)
        response.raise_for_status()

        html = response.text
        text = await asyncio.to_thread(trafilatura.extract, html, include_tables=True, include_links=True)

        if not text:
            return f"Error: Could not extract meaningful content from {url}"

        return text[:MAX_CONTENT_LENGTH]

    except httpx.HTTPStatusError as e:
        return f"Error: HTTP error {e.response.status_code} for {url}: {e.response.reason_phrase}"
    except httpx.RequestError as e:
        return f"Error: Failed to retrieve content from {url}: {e}"
    except (ValueError, TypeError, RuntimeError) as e:
        return f"Error: An unexpected error occurred while processing {url}: {e}"


@tool(
    agent=[MAIN_AGENT_NAME, "ResearchAgent", "JediAgent"],
    label="Get URL Context",
    tags=["web", "search", "url"],
    group="Web & Search",
    icon="globe_alt",
)
async def get_url_context(urls: list[str]) -> dict[str, str]:
    """
    Asynchronously fetches and extracts the main content from a list of URLs.
    This tool is useful for gathering context from online articles, documentation,
    or other web resources.

    Args:
        urls: One or more full URLs to retrieve text from. Must not be empty.
    """
    if not urls:
        raise ToolError(
            message="The 'urls' parameter cannot be empty.",
            tool_name="get_url_context",
        )

    async with httpx.AsyncClient(headers={"User-Agent": "Mozilla/5.0 (compatible; Agent/1.0)"}) as client:
        tasks: list[Coroutine[Any, Any, tuple[str, str]]] = []

        async def task_wrapper(url: str) -> tuple[str, str]:
            result = await _fetch_and_parse(client, url)
            return url, result

        for url in urls:
            tasks.append(task_wrapper(url))

        results = await asyncio.gather(*tasks, return_exceptions=True)

        final_results: dict[str, str] = {}
        for res in results:
            if isinstance(res, Exception):
                logger.warning(f"Unexpected exception in asyncio.gather for get_url_context: {res}")
            else:
                url, content = res
                final_results[url] = content

    return final_results
