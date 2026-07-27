import asyncio
from collections.abc import AsyncGenerator
from typing import Annotated, Any, NoReturn

import httpx
from pydantic import Field

from framework import tool
from framework.exceptions import ToolError
from framework.integrations.availability import resolve_required_integration_api_key
from framework.integrations.perplexity import (
    PERPLEXITY_DISPLAY_NAME,
    PERPLEXITY_INTEGRATION_ID,
    PERPLEXITY_SONAR_ENDPOINT,
    PERPLEXITY_SONAR_MODEL,
)
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.tools.progress import ToolProgress
from tools.research.validation import require_int_range

logger = get_logger()

MAX_SEARCH_WEB_RESULTS = 10
MAX_PERPLEXITY_ERROR_CHARS = 500
TOOL_NAME = "search_web"
SEARCH_WEB_TIMEOUT_SECONDS = 100.0
PERPLEXITY_REQUEST_TIMEOUT_SECONDS = 80.0
PERPLEXITY_HTTP_TIMEOUT = httpx.Timeout(75.0, connect=10.0, write=10.0, pool=5.0)
SearchWebResultCount = Annotated[int, Field(ge=1, le=MAX_SEARCH_WEB_RESULTS)]
_http_clients_by_loop: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}


def _get_perplexity_http_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _http_clients_by_loop.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=PERPLEXITY_HTTP_TIMEOUT,
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            http2=True,
        )
        _http_clients_by_loop[loop] = client
    return client


async def close_perplexity_http_clients() -> None:
    clients = list(_http_clients_by_loop.values())
    _http_clients_by_loop.clear()
    for client in clients:
        if not client.is_closed:
            await client.aclose()


def _require_query(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(
            "query must be a non-empty string",
            tool_name=TOOL_NAME,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    return value.strip()


def _require_num_results(value: Any) -> int:
    try:
        return require_int_range(value, minimum=1, maximum=MAX_SEARCH_WEB_RESULTS, field_name="num_results")
    except ValueError as exc:
        raise ToolError(
            str(exc),
            tool_name=TOOL_NAME,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        ) from exc


def _raise_perplexity_status_error(status: int, raw: str) -> NoReturn:
    detail = redact_text(raw, max_chars=MAX_PERPLEXITY_ERROR_CHARS)
    if status == 429:
        raise ToolError(
            f"Perplexity rate limit exceeded: {detail}",
            tool_name=TOOL_NAME,
            error_type="RATE_LIMITED",
            is_retryable=True,
        )
    if status in {401, 403}:
        raise ToolError(
            f"Perplexity credentials were rejected: {detail}",
            tool_name=TOOL_NAME,
            error_type="CONFIGURATION_ERROR",
            is_retryable=False,
        )
    if status == 400:
        raise ToolError(
            f"Perplexity rejected the search request: {detail}",
            tool_name=TOOL_NAME,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )

    raise ToolError(
        f"Perplexity API error: {status} - {detail}",
        tool_name=TOOL_NAME,
        error_type="PROVIDER_ERROR",
        is_retryable=status >= 500,
    )


@tool(
    label="Search Web",
    icon="perplexity",
    tags=["web", "search", "internet", "perplexity", "ai-enhanced"],
    group="Web & Search",
    timeline_source="web",
    show_in_panel=False,
    evictable=True,
    timeout=SEARCH_WEB_TIMEOUT_SECONDS,
    integration_dependencies=({"provider_id": "perplexity", "capability": "web_search"},),
)
async def search_web(
    query: str,
    num_results: SearchWebResultCount = 3,
    include_metadata: bool = True,
) -> AsyncGenerator[dict[str, Any] | ToolProgress, None]:
    """
    Search the web using Perplexity AI for intelligent, research-focused results.

    Perplexity uses LLMs to understand queries, rank results by relevance, filter quality sources,
    and synthesize factual responses. Returns both an AI-generated synthesis and individual sources.

    Args:
        query: The search query.
        num_results: Max result items to return. The first item is the AI synthesis when Perplexity returns one; it
            consumes one slot, so num_results=3 returns the synthesis plus up to 2 sources.
        include_metadata: Include result classification fields such as source type, title, and date. Source URLs stay in
            the result content so they are not repeated in metadata.

    Returns:
        Progress updates followed by the final web search result.
    """
    query = _require_query(query)
    num_results = _require_num_results(num_results)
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


async def search_web_text(
    query: str,
    num_results: SearchWebResultCount = 3,
    include_metadata: bool = True,
) -> dict[str, Any]:
    """Public coroutine helper that returns the search payload directly.

    The ``@tool``-decorated ``search_web`` is an async generator (it yields
    ToolProgress + the final result), which is awkward to consume from
    non-tool call sites. Other framework services (the brand autofill
    web-context grounding step in particular) need just the result dict
    — they call this helper instead of synthesizing the generator
    consumption boilerplate around the tool entrypoint.
    """
    query = _require_query(query)
    num_results = _require_num_results(num_results)
    try:
        api_key = await resolve_required_integration_api_key(
            "perplexity",
            integration_id=PERPLEXITY_INTEGRATION_ID,
            tool_name=TOOL_NAME,
            display_name=PERPLEXITY_DISPLAY_NAME,
        )
    except ToolError as exc:
        if exc.error_type == "INTEGRATION_NOT_CONFIGURED":
            raise ToolError(
                "Perplexity key not configured for this tenant - an admin can add it under LLM config / external keys.",
                tool_name=TOOL_NAME,
                error_type="CONFIGURATION_ERROR",
                is_retryable=False,
            ) from exc
        raise

    logger.info(f"Making request to Perplexity API with query: {query}")
    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "model": PERPLEXITY_SONAR_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": "You are a search assistant. Provide factual, concise information from the web.",
                },
                {"role": "user", "content": query},
            ],
        }

        async with asyncio.timeout(PERPLEXITY_REQUEST_TIMEOUT_SECONDS):
            response = await _get_perplexity_http_client().post(
                PERPLEXITY_SONAR_ENDPOINT,
                headers=headers,
                json=payload,
            )

        if response.status_code != 200:
            _raise_perplexity_status_error(response.status_code, response.text)

        try:
            response_json = response.json()
        except (ValueError, httpx.DecodingError) as exc:
            raise ToolError(
                "Perplexity returned malformed JSON.",
                tool_name=TOOL_NAME,
                error_type="PROVIDER_ERROR",
                is_retryable=False,
            ) from exc
        if not isinstance(response_json, dict):
            raise ToolError(
                "Perplexity returned a non-object response.",
                tool_name=TOOL_NAME,
                error_type="PROVIDER_ERROR",
                is_retryable=False,
            )

        ai_synthesis = ""
        choices = response_json.get("choices")
        if isinstance(choices, list) and choices:
            first_choice = choices[0] if isinstance(choices[0], dict) else {}
            message = first_choice.get("message") if isinstance(first_choice.get("message"), dict) else {}
            message_content = message.get("content", "")
            ai_synthesis = message_content if isinstance(message_content, str) else ""

        raw_search_results = response_json.get("search_results")
        search_results = raw_search_results if isinstance(raw_search_results, list) else []
        source_results = [result for result in search_results if isinstance(result, dict)]

        if not source_results and not ai_synthesis:
            return _empty_search_response(
                query,
                include_metadata,
                reason="no_results_found",
                source_count=len(source_results),
            )

        result_items: list[dict[str, Any]] = []
        if ai_synthesis:
            content = f"**AI Research Overview**\n\n{ai_synthesis}"
            result_items.append(
                {
                    "content": content,
                    "metadata": _synthesis_metadata(
                        source_count=len(source_results),
                    ),
                }
            )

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
                            source=result,
                        ),
                    }
                )
        elif ai_synthesis:
            paragraphs = [p.strip() for p in ai_synthesis.split("\n\n") if p.strip() and len(p) > 100]
            if len(paragraphs) > 1 and len(paragraphs) <= num_results:
                result_items = []
                for i, paragraph in enumerate(paragraphs[:num_results]):
                    content = f"**AI Research Overview - Section {i + 1}**\n\n{paragraph}"
                    result_items.append(
                        {
                            "content": content,
                            "metadata": _synthesis_metadata(
                                source_count=len(source_results),
                                title=f"Perplexity AI Research Overview - Section {i + 1}",
                            ),
                        }
                    )

        if not result_items:
            return _empty_search_response(
                query,
                include_metadata,
                reason="no_content_found",
                source_count=len(source_results),
            )

        result_items = result_items[:num_results]
        if include_metadata:
            return {
                "results": [{"content": item["content"], "metadata": item["metadata"]} for item in result_items],
                "search_metadata": {
                    "query": query,
                    "engine": "perplexity",
                    "num_results": len(result_items),
                    "has_ai_synthesis": bool(ai_synthesis),
                    "total_sources": len(source_results),
                },
            }
        return {"results": [item["content"] for item in result_items]}

    except TimeoutError as e:
        logger.error("Perplexity request exceeded its total timeout")
        raise ToolError(
            "Perplexity request timed out.",
            tool_name=TOOL_NAME,
            error_type="PROVIDER_ERROR",
            is_retryable=True,
        ) from e
    except httpx.HTTPError as e:
        logger.error(f"HTTP error occurred: {str(e)}")
        raise ToolError(
            f"Perplexity request failed: {str(e)}",
            tool_name=TOOL_NAME,
            error_type="PROVIDER_ERROR",
            is_retryable=True,
        ) from e


def _empty_search_response(
    query: str,
    include_metadata: bool,
    *,
    reason: str,
    source_count: int,
) -> dict[str, Any]:
    if not include_metadata:
        return {"results": []}

    return {
        "results": [],
        "search_metadata": {
            "query": query,
            "engine": "perplexity",
            "num_results": 0,
            "has_ai_synthesis": False,
            "total_sources": source_count,
            "no_results_reason": reason,
        },
    }


def _synthesis_metadata(
    *,
    source_count: int,
    title: str = "Perplexity AI Research Overview",
) -> dict[str, Any]:
    return {
        "source_type": "ai_synthesis",
        "source_title": title,
        "source_date": "",
        "synthesis_sources": source_count,
    }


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


def _individual_source_metadata(*, source: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_type": "individual_source",
        "source_title": _field_text(source, "title"),
        "source_date": _field_text(source, "date"),
    }


def _field_text(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""
