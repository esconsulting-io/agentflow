"""HTTP/2 + connection pooling + provider prewarming for LiteLLM.

Purpose
-------

Every request LiteLLM makes to an LLM provider (OpenAI, Anthropic, xAI,
Gemini, etc.) goes through an ``httpx.AsyncClient``. By default, LiteLLM
lets httpx pick the protocol (typically HTTP/1.1) and uses its own
client-per-request lifecycle. Two latency wins are available:

1. **HTTP/2 multiplexing.** HTTP/2 lets multiple concurrent LLM calls
   share a single TCP connection to the same provider host, eliminating
   per-request TCP+TLS handshake overhead for all but the first call.
   Combined with LiteLLM's ``_llm_semaphore`` (cap of 30 concurrent
   outbound calls), this can save 50-150ms of handshake time per
   request on burst traffic.

2. **Connection prewarming at lifespan startup.** Even with HTTP/2,
   the *first* request per worker still pays the initial TCP+TLS
   handshake (50-300ms depending on network). Prewarming issues a
   cheap HEAD against each provider base URL at ASGI startup so the
   pool has warm connections before the first real user request.

Both are gated on ``h2`` being installed (LiteLLM pulls it in via its
own deps, but we check defensively so this module is safe to import in
any environment). Both are wired in via ``install_shared_http_client``
at ``LiteLLMService.__init__`` and ``prewarm_provider_connections`` in
the ASGI lifespan hook.
"""

from __future__ import annotations

import asyncio
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# Providers we prewarm at startup. Keyed by LiteLLM provider prefix so a
# deployment that only talks to a subset of providers still gets the
# warm connections it needs. Each URL is a base host we can send a
# TLS-handshake-only GET to — we don't care about the response body.
_PROVIDER_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models",
    "xai": "https://api.x.ai/v1/models",
    "google": "https://generativelanguage.googleapis.com/v1beta/models",
}


# Connection pool limits sized for typical agentflow workloads:
# - ``max_keepalive_connections=50``: enough for several concurrent
#   providers × multiple in-flight requests each; httpx multiplexes
#   over HTTP/2 so fewer TCP sockets than HTTP/1.1.
# - ``max_connections=100``: hard ceiling per worker; matches or
#   slightly exceeds the LLM semaphore so we don't create sockets that
#   can't be used.
# - ``keepalive_expiry=90``: keep connections warm for 90s of idle so
#   providers don't see a churn storm during low-traffic windows.
_DEFAULT_KEEPALIVE = 50
_DEFAULT_MAX_CONNECTIONS = 100
_DEFAULT_KEEPALIVE_EXPIRY = 90.0


_shared_client: Any | None = None
_http2_available: bool | None = None


def _check_http2_available() -> bool:
    """Return True when the ``h2`` package (HTTP/2 support) is importable.

    LiteLLM lists ``h2`` in its own deps but we check defensively so
    environments that strip optional extras fall back to HTTP/1.1
    gracefully instead of crashing on client init.
    """
    global _http2_available
    if _http2_available is not None:
        return _http2_available
    try:
        import h2  # type: ignore[import-not-found]  # noqa: F401

        _http2_available = True
    except ImportError:
        _http2_available = False
        logger.info("HTTP/2 support unavailable (h2 package not installed); LiteLLM client will fall back to HTTP/1.1")
    return _http2_available


def install_shared_http_client(litellm_module: Any) -> Any | None:
    """Install a shared HTTP/2-enabled ``httpx.AsyncClient`` on LiteLLM.

    LiteLLM exposes ``aclient_session`` (and ``client_session`` for
    sync) as module-level globals that callers can set to a
    preconfigured client. When set, all LiteLLM requests route through
    our client, inheriting its HTTP/2 support and connection pooling.

    Idempotent: subsequent calls return the already-installed client.
    Returns None if ``httpx`` is unavailable (shouldn't happen in any
    real deployment, but defensively handled).
    """
    global _shared_client
    if _shared_client is not None:
        return _shared_client

    try:
        import httpx
    except ImportError:
        logger.warning("httpx not available; skipping shared HTTP client install")
        return None

    http2_enabled = _check_http2_available()

    try:
        _shared_client = httpx.AsyncClient(
            http2=http2_enabled,
            limits=httpx.Limits(
                max_keepalive_connections=_DEFAULT_KEEPALIVE,
                max_connections=_DEFAULT_MAX_CONNECTIONS,
                keepalive_expiry=_DEFAULT_KEEPALIVE_EXPIRY,
            ),
            timeout=httpx.Timeout(120.0, connect=10.0),
            follow_redirects=True,
        )
    except Exception as e:  # noqa: BLE001 — tolerate unusual httpx configs
        logger.warning("Failed to build shared httpx AsyncClient: %s", e)
        return None

    # LiteLLM's ``aclient_session`` attribute is consumed by its async
    # HTTP handlers for all provider calls when set. Setting it at
    # service-init time replaces LiteLLM's default per-request client.
    try:
        litellm_module.aclient_session = _shared_client
    except Exception as e:  # noqa: BLE001 — unusual module surface
        logger.warning("Failed to attach shared httpx client to LiteLLM module: %s", e)
        return _shared_client

    logger.info(
        "LiteLLM shared HTTP client installed (http2=%s, keepalive=%d, max_conn=%d)",
        http2_enabled,
        _DEFAULT_KEEPALIVE,
        _DEFAULT_MAX_CONNECTIONS,
    )
    return _shared_client


async def _warm_single_provider(client: Any, url: str, provider: str) -> None:
    """Fire a single HEAD/GET against a provider to establish TCP+TLS.

    We don't care about the response — a 401/403/404 is totally fine,
    it means the TLS handshake completed and the connection is in the
    pool for the next real request. We log but never raise.
    """
    try:
        # HEAD is lighter than GET on endpoints that support it; fall
        # through to GET if the provider doesn't. Either way, we just
        # want the TLS handshake to land.
        response = await client.head(url, timeout=5.0)
        logger.info(
            "Prewarmed %s connection (status=%d, http_version=%s)",
            provider,
            response.status_code,
            getattr(response, "http_version", "unknown"),
        )
    except Exception as e:  # noqa: BLE001 — prewarm is best-effort
        logger.debug("Prewarm failed for %s (%s): %s", provider, url, e)


async def prewarm_provider_connections(
    providers: list[str] | None = None,
    timeout_total: float = 10.0,
) -> None:
    """Issue cheap TLS-handshake-only requests to each provider so the
    connection pool is warm before the first user request lands.

    Non-blocking in the sense that we cap the total wait time at
    ``timeout_total`` — providers that don't respond within the window
    get skipped and we move on. This is fire-and-forget latency; we
    never want a slow provider prewarm to delay app startup.

    Args:
        providers: Optional subset of provider prefixes to warm
            (e.g. ``[\"openai\", \"anthropic\"]``). Defaults to all.
        timeout_total: Cap on total wait across all prewarm tasks.
    """
    if _shared_client is None:
        logger.debug("Skipping prewarm: shared HTTP client not installed")
        return

    selected = providers or list(_PROVIDER_BASE_URLS.keys())
    tasks = []
    for provider in selected:
        url = _PROVIDER_BASE_URLS.get(provider)
        if not url:
            continue
        tasks.append(asyncio.create_task(_warm_single_provider(_shared_client, url, provider)))

    if not tasks:
        return

    try:
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout_total)
    except asyncio.TimeoutError:
        logger.info(
            "Provider prewarm exceeded %.1fs budget; continuing startup with partial warmup",
            timeout_total,
        )
        for task in tasks:
            if not task.done():
                task.cancel()


async def close_shared_http_client() -> None:
    """Gracefully close the shared HTTP client at shutdown.

    Called from the lifespan ``finally`` block so worker processes don't
    leave hanging sockets. Idempotent and exception-tolerant.
    """
    global _shared_client
    if _shared_client is None:
        return
    try:
        await _shared_client.aclose()
    except Exception as e:  # noqa: BLE001 — tolerate any close error
        logger.debug("Shared HTTP client close raised: %s", e)
    finally:
        _shared_client = None


def _reset_for_testing() -> None:
    """Test helper: drop all module state."""
    global _shared_client, _http2_available
    _shared_client = None
    _http2_available = None
