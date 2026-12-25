"""The web search client: provider resolution, the pooled HTTP request and the per-tenant response cache.

The bundled ``search_web`` tool (``tools/research/search_web.py``) and framework code that searches without a tool call
(``framework.first_party.brand.website``) share this client, so both search with the same provider, key, retries and
cache. Errors are ``ToolError``s named for the ``search_web`` tool, whose contract they are.
"""

import asyncio
from datetime import date
import random
from typing import Annotated, Any, NoReturn

import httpx
from pydantic import Field

from agentflow_core.connections.workspace_keys import WorkspaceApiKeyUnavailable, resolve_tenant_workspace_api_key
from agentflow_core.content_provenance import UNTRUSTED_WEB
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.exceptions import ToolError
from agentflow_core.integrations.web_search import (
    WebSearchProviderUnresolved,
    resolve_web_search_provider,
)
from agentflow_core.integrations.web_search_providers import WEB_SEARCH_PROVIDERS
from agentflow_core.integrations.web_search_providers.contract import (
    WebSearchProvider,
    WebSearchResponseShapeError,
    WebSearchSource,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.integrations import integration_error_details
from agentflow_core.provider_catalog.web_search import WEB_SEARCH_CAPABILITY
from agentflow_core.result_cache.registry import TTL_REALTIME
from agentflow_core.security.redaction import redact_text
from agentflow_core.settings.tenant_web_search import get_tenant_web_search_provider
from agentflow_core.utils.client_registry import ClientRegistry, client_pool_closers
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.http_headers import parse_retry_after
from agentflow_core.utils.loop_local import LoopKeyed
from agentflow_core.utils.single_flight_cache import SingleFlightTtlCache
from agentflow_core.utils.validation import require_int_range, trimmed_str_or_none

logger = get_logger()

MAX_SEARCH_WEB_RESULTS = 10
MAX_PROVIDER_ERROR_CHARS = 500
TOOL_NAME = "search_web"
SEARCH_WEB_RESULT_TYPE = "search_web_result"
PROVIDER_REQUEST_TIMEOUT_SECONDS = 80.0
PROVIDER_HTTP_TIMEOUT = httpx.Timeout(75.0, connect=10.0, write=10.0, pool=5.0)
PROVIDER_RETRY_STATUS_CODES = frozenset({502, 503, 504})
PROVIDER_RETRY_BACKOFF_SECONDS = (0.5, 1.0)
# Parallel research workers burst many searches at once and providers answer bursts with 429s. Cap in-flight
# requests per provider per process (each replica has its own cap) and wait out the provider's Retry-After on a 429
# instead of failing the search.
MAX_CONCURRENT_PROVIDER_REQUESTS = 3
MAX_RATE_LIMIT_RETRIES = 2
DEFAULT_RETRY_AFTER_SECONDS = 2.0
MAX_RETRY_AFTER_SECONDS = 15.0
SEARCH_RESPONSE_CACHE_TTL_SECONDS = TTL_REALTIME
SEARCH_RESPONSE_CACHE_MAX_ENTRIES = 256

SearchWebResultCount = Annotated[int, Field(ge=1, le=MAX_SEARCH_WEB_RESULTS)]

# Per loop and provider; a gate lives while a request holds or waits on it.
_request_gates: LoopKeyed[str, asyncio.Semaphore] = LoopKeyed(
    lambda: asyncio.Semaphore(MAX_CONCURRENT_PROVIDER_REQUESTS)
)

SearchCacheKey = tuple[str, str, str, int, date | None]
_search_responses: SingleFlightTtlCache[SearchCacheKey, tuple[WebSearchSource, ...]] = SingleFlightTtlCache(
    name="search_web",
    max_entries=SEARCH_RESPONSE_CACHE_MAX_ENTRIES,
    ttl_seconds=SEARCH_RESPONSE_CACHE_TTL_SECONDS,
)


def _new_http_client(_loop: asyncio.AbstractEventLoop) -> httpx.AsyncClient:
    return create_http_client(
        timeout=PROVIDER_HTTP_TIMEOUT,
        limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
        http2=True,
    )


# One client per event loop, closed by lifespan shutdown.
_http_clients: ClientRegistry[asyncio.AbstractEventLoop, httpx.AsyncClient] = ClientRegistry(
    _new_http_client, is_closed=lambda client: client.is_closed
)


def get_web_search_http_client() -> httpx.AsyncClient:
    return _http_clients.get(asyncio.get_running_loop())


def _get_request_gate(provider: WebSearchProvider) -> asyncio.Semaphore:
    return _request_gates.get(provider.provider_id)


def _retry_after_seconds(response: httpx.Response) -> float:
    """The provider's Retry-After in seconds, bounded; the default when the header is absent or not a valid value."""
    seconds = parse_retry_after(response.headers.get("retry-after"))
    return min(DEFAULT_RETRY_AFTER_SECONDS if seconds is None else seconds, MAX_RETRY_AFTER_SECONDS)


async def close_web_search_http_clients() -> None:
    for client in _http_clients.drain():
        if not client.is_closed:
            await client.aclose()


client_pool_closers["web_search_http_client"] = close_web_search_http_clients


def _require_query(value: Any) -> str:
    trimmed = trimmed_str_or_none(value)
    if trimmed is None:
        raise ToolError(
            "query must be a non-empty string",
            tool_name=TOOL_NAME,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    return trimmed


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


def _configuration_error(message: str, *, details: dict[str, str]) -> ToolError:
    """A CONFIGURATION_ERROR whose ``details`` name the integration (id and display name) or capability to set up."""
    return ToolError(
        message, tool_name=TOOL_NAME, error_type="CONFIGURATION_ERROR", is_retryable=False, details=details
    )


def _raise_provider_status_error(provider: WebSearchProvider, status: int, raw: str) -> NoReturn:
    detail = redact_text(raw, max_chars=MAX_PROVIDER_ERROR_CHARS)
    logger.warning(
        f"{provider.display_name} returned HTTP {status}",
        event="search_web.provider_status_error",
        data={"provider": provider.provider_id, "status": status, "detail": detail},
    )
    if status == 429:
        raise ToolError(
            f"{provider.display_name} rate limit exceeded: {detail}",
            tool_name=TOOL_NAME,
            error_type="RATE_LIMITED",
            is_retryable=True,
        )
    if status in {401, 403}:
        raise _configuration_error(
            f"{provider.display_name} credentials were rejected: {detail}",
            details=integration_error_details(provider.provider_id),
        )
    if status in {400, 422}:
        raise ToolError(
            f"{provider.display_name} rejected the search request: {detail}",
            tool_name=TOOL_NAME,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )

    raise ToolError(
        f"{provider.display_name} API error: {status} - {detail}",
        tool_name=TOOL_NAME,
        error_type="PROVIDER_ERROR",
        is_retryable=status >= 500,
    )


async def search_web_text(
    query: str,
    num_results: SearchWebResultCount = 3,
) -> dict[str, Any]:
    """Return the ``search_web_result`` without progress events or ``cite`` handles, for a non-tool caller."""
    query = _require_query(query)
    num_results = _require_num_results(num_results)
    tenant_id = search_tenant_id()
    provider = await _resolve_web_search_provider(tenant_id)
    api_key = await _workspace_api_key(provider, tenant_id)
    sources = await search_sources(provider, tenant_id, query, api_key, limit=num_results, published_after=None)
    return build_search_web_result(provider, query, sources, recency=None, published_after=None)


def build_search_web_result(
    provider: WebSearchProvider,
    query: str,
    sources: tuple[WebSearchSource, ...],
    *,
    recency: str | None,
    published_after: date | None,
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for index, source in enumerate(sources, start=1):
        row: dict[str, Any] = {"index": index}
        if source.date:
            row["date"] = source.date
        row["citation"] = source.to_citation()
        rows.append(row)

    result: dict[str, Any] = {
        "type": SEARCH_WEB_RESULT_TYPE,
        "query": query,
        "provider": provider.provider_id,
        "recency": recency,
        "published_after": published_after.isoformat() if published_after is not None else None,
        "sources": rows,
        "content_trust": UNTRUSTED_WEB,
    }
    if not rows:
        result["no_results_reason"] = "no_results_found"
    return result


def search_tenant_id() -> str | None:
    """Return the tenant whose provider key serves this search, matching tenant key resolution."""
    tool_tenant_id = get_tenant_id()
    if tool_tenant_id is not None:
        return tool_tenant_id
    return get_current_tenant()


async def _resolve_web_search_provider(tenant_id: str | None) -> WebSearchProvider:
    selected = await get_tenant_web_search_provider() if tenant_id is not None else None
    try:
        provider_id = await resolve_web_search_provider(selected, tenant_id=tenant_id)
    except WebSearchProviderUnresolved as exc:
        if exc.integration_id is None:
            details = {"capability": WEB_SEARCH_CAPABILITY}
        else:
            details = integration_error_details(exc.integration_id)
        raise _configuration_error(str(exc), details=details) from exc
    return WEB_SEARCH_PROVIDERS[provider_id]


async def _workspace_api_key(provider: WebSearchProvider, tenant_id: str | None) -> str:
    """The workspace key of the provider ``search_web_text`` searches with."""
    if tenant_id is None:
        raise _configuration_error(
            "Web search needs a workspace; no tenant is bound to this search.",
            details=integration_error_details(provider.provider_id),
        )
    try:
        api_key = await resolve_tenant_workspace_api_key(tenant_id, provider_id=provider.provider_id)
    except WorkspaceApiKeyUnavailable as exc:
        raise _configuration_error(
            f"{str(exc).removesuffix('.')}; tell the user an admin can add one in Integrations settings. Do not retry.",
            details=integration_error_details(provider.provider_id),
        ) from exc
    return api_key.value("api_key")


async def search_sources(
    provider: WebSearchProvider,
    tenant_id: str | None,
    query: str,
    api_key: str,
    *,
    limit: int,
    published_after: date | None,
) -> tuple[WebSearchSource, ...]:
    """Serve one tenant's search from its TTL cache, a shared in-flight request, or a new provider call.

    The cache and single-flight map are per process and keyed by tenant, provider, normalized query, limit, and
    published-after date, so a response is never reused across tenants or providers. A search without a tenant
    bypasses both.
    """
    logger.info(
        f"{provider.display_name} search requested",
        event="search_web.request",
        data={
            "provider": provider.provider_id,
            "query_chars": len(query),
            "limit": limit,
            "published_after": published_after.isoformat() if published_after is not None else None,
        },
    )
    if tenant_id is None:
        return await _request_search(provider, query, api_key, limit=limit, published_after=published_after)

    cache_key: SearchCacheKey = (
        tenant_id,
        provider.provider_id,
        " ".join(query.split()).casefold(),
        limit,
        published_after,
    )
    return await _search_responses.get_or_load(
        cache_key,
        lambda: _request_search(provider, query, api_key, limit=limit, published_after=published_after),
    )


async def _request_search(
    provider: WebSearchProvider, query: str, api_key: str, *, limit: int, published_after: date | None
) -> tuple[WebSearchSource, ...]:
    headers = {
        **provider.auth_headers(api_key),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    payload = provider.build_request(query, limit, published_after)
    try:
        async with asyncio.timeout(PROVIDER_REQUEST_TIMEOUT_SECONDS), _get_request_gate(provider):
            for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
                response = await _post_search(provider, headers=headers, payload=payload)
                if response.status_code != 429 or attempt == MAX_RATE_LIMIT_RETRIES:
                    break
                retry_after = _retry_after_seconds(response)
                logger.warning(
                    f"{provider.display_name} rate limited the search; retrying in {retry_after:.1f}s "
                    f"(attempt {attempt + 1}/{MAX_RATE_LIMIT_RETRIES})",
                    event="search_web.rate_limit_retry",
                    data={"provider": provider.provider_id, "attempt": attempt + 1, "retry_after_s": retry_after},
                )
                await asyncio.sleep(retry_after)
    except TimeoutError as exc:
        logger.warning(
            f"{provider.display_name} request exceeded its total timeout",
            event="search_web.provider_timeout",
            data={"provider": provider.provider_id, "timeout_s": PROVIDER_REQUEST_TIMEOUT_SECONDS},
        )
        raise ToolError(
            f"{provider.display_name} request timed out.",
            tool_name=TOOL_NAME,
            error_type="PROVIDER_ERROR",
            is_retryable=True,
        ) from exc
    except httpx.HTTPError as exc:
        error = redact_text(str(exc), max_chars=MAX_PROVIDER_ERROR_CHARS)
        logger.warning(
            f"{provider.display_name} transport error: {type(exc).__name__}",
            event="search_web.provider_transport_error",
            data={"provider": provider.provider_id, "error_class": type(exc).__name__, "error": error},
        )
        raise ToolError(
            f"{provider.display_name} request failed: {error}",
            tool_name=TOOL_NAME,
            error_type="PROVIDER_ERROR",
            is_retryable=True,
        ) from exc

    if response.status_code != 200:
        _raise_provider_status_error(provider, response.status_code, response.text)

    try:
        response_json = response.json()
    except (ValueError, httpx.DecodingError) as exc:
        raise ToolError(
            f"{provider.display_name} returned malformed JSON.",
            tool_name=TOOL_NAME,
            error_type="PROVIDER_ERROR",
            is_retryable=True,
        ) from exc
    try:
        sources = provider.parse_response(response_json)
    except WebSearchResponseShapeError as exc:
        logger.warning(
            f"{provider.display_name} returned an unexpected response shape",
            event="search_web.provider_shape_error",
            data={"provider": provider.provider_id, "detail": str(exc)},
        )
        raise ToolError(
            f"{provider.display_name} returned an unexpected response shape.",
            tool_name=TOOL_NAME,
            error_type="PROVIDER_ERROR",
            is_retryable=True,
        ) from exc
    return sources[:limit]


async def _post_search(
    provider: WebSearchProvider, *, headers: dict[str, str], payload: dict[str, Any]
) -> httpx.Response:
    """POST the search, retrying once after a connect/protocol failure or HTTP 502/503/504."""
    client = get_web_search_http_client()
    try:
        response = await client.post(provider.endpoint, headers=headers, json=payload)
    except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
        retry_reason = type(exc).__name__
    else:
        if response.status_code not in PROVIDER_RETRY_STATUS_CODES:
            return response
        retry_reason = f"HTTP {response.status_code}"

    backoff_seconds = random.uniform(*PROVIDER_RETRY_BACKOFF_SECONDS)
    logger.warning(
        f"Retrying {provider.display_name} search after transient failure: {retry_reason}",
        event="search_web.provider_retry",
        data={"provider": provider.provider_id, "reason": retry_reason, "backoff_s": round(backoff_seconds, 3)},
    )
    await asyncio.sleep(backoff_seconds)
    return await client.post(provider.endpoint, headers=headers, json=payload)
