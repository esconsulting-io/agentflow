"""
This tool provides functionality to fetch and extract the main textual content from a list of URLs.
It's designed to be used by agents that need to gather context from web pages.
"""

import asyncio
from collections.abc import Coroutine
from typing import Any

import httpx
from bs4 import BeautifulSoup

from config.settings import MASTER_AGENT_NAME
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Default timeout for HTTP requests
DEFAULT_TIMEOUT = 10
# Maximum content length to prevent token bloat
MAX_CONTENT_LENGTH = 15000


async def _fetch_and_parse(client: httpx.AsyncClient, url: str) -> str:
    """
    Fetches a single URL, parses its content, and returns the main text.
    """
    try:
        response = await client.get(url, follow_redirects=True, timeout=DEFAULT_TIMEOUT)
        response.raise_for_status()

        soup = BeautifulSoup(response.text, "html.parser")

        # Remove scripts, styles, nav, footer, etc. to isolate main content
        for tag in soup(
            [
                "script",
                "style",
                "header",
                "footer",
                "nav",
                "aside",
                "form",
                "meta",
                "link",
            ]
        ):
            tag.decompose()

        # Get the main text, separating lines and stripping whitespace
        text = soup.get_text(separator="\n")
        lines = [line.strip() for line in text.splitlines()]
        filtered_text = "\n".join(line for line in lines if line)

        # Truncate to max_length to prevent overload
        return filtered_text[:MAX_CONTENT_LENGTH]

    except httpx.HTTPStatusError as e:
        error_message = f"HTTP error {e.response.status_code} for {url}: {e.response.reason_phrase}"
        return f"Error: {error_message}"
    except httpx.RequestError as e:
        error_message = f"Failed to retrieve content from {url}: {str(e)}"
        return f"Error: {error_message}"
    except Exception as e:
        error_message = f"An unexpected error occurred while processing {url}: {str(e)}"
        return f"Error: {error_message}"


@tool(
    agent=[MASTER_AGENT_NAME, "ResearchAgent"],
    label="Get URL Context",
    tags=["web", "search", "url"],
    group="Web & Search",
    icon="globe_alt",
)
async def get_url_context(urls: list[str]) -> dict[str, str]:
    """
    Asynchronously fetches and extracts the main content from a list of URLs. This tool is useful for gathering context from online articles, documentation, or other web resources.

    Args:
        urls (List[str]): A list of one or more full URLs to retrieve text from.

    Returns:
        Dict[str, str]: A dictionary where keys are the original URLs and values are the extracted text content or an error message.

    Examples:
        >>> get_url_context(urls=["https://en.wikipedia.org/wiki/OpenAI"])
        {'https://en.wikipedia.org/wiki/OpenAI': 'OpenAI is an American artificial intelligence (AI) research organization...'}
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
                # This should ideally not happen as _fetch_and_parse handles exceptions,
                # but it's good practice to handle it.
                error_str = f"Error during task execution: {str(res)}"
                # We don't know which URL failed here, this is a limitation of this error handling approach.
                # A more complex setup would be needed to associate exceptions back to URLs.
                # For now, we'll log it and skip.
                logger.warning(f"Unexpected exception in asyncio.gather for get_url_context: {error_str}")
            else:
                url, content = res
                final_results[url] = content

    return final_results
