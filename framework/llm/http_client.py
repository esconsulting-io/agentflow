"""HTTP/2 + connection pooling + provider prewarming for LiteLLM.

Purpose
-------

Every request LiteLLM makes to an HTTP-backed LLM provider (OpenAI, Anthropic,
xAI, Gemini, etc.) goes through an ``httpx.AsyncClient``. By default, LiteLLM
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

Two LiteLLM call paths, one pool
--------------------------------

LiteLLM reaches the shared client differently depending on the API:

* **Chat completions** — ``BaseOpenAILLM._get_async_http_client()``
  returns ``litellm.aclient_session`` when it is set, so installing the
  client on the module is enough.
* **Responses API** — ``async_response_api_handler`` never consults
  ``aclient_session``. It builds (and caches per provider) its own
  ``AsyncHTTPHandler``, which defaults to LiteLLM's aiohttp transport
  with none of our pool limits, timeouts, or HTTP/2 setting — unless the
  caller passes one as ``client=``.

``install_shared_responses_client`` supplies that handler, bound to the
*same* ``httpx.AsyncClient`` the chat path uses. There is exactly one
connection pool per worker, so prewarming warms both call paths and the
tuning below applies to both.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
from contextvars import ContextVar
import importlib.util
import time
from typing import Any, TypedDict

from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text

logger = get_logger()


# Per-request timings, published by the httpx event hooks below and read by
# the caller that opened the span. A ContextVar rather than a parameter because
# the hooks fire deep inside LiteLLM, which offers no way to thread a handle
# through. Hooks run in the task that issued the request, so each concurrent LLM
# call sees only its own record.
class RequestTiming(TypedDict, total=False):
    dispatched_at: float
    headers_at: float
    first_http_status: int
    first_provider_request_id: str
    first_content_type: str


_request_timing: ContextVar[RequestTiming | None] = ContextVar(
    "agentflow_llm_request_timing",
    default=None,
)


@contextlib.contextmanager
def capture_request_timing() -> Iterator[RequestTiming]:
    """Collect httpx hook timings for the LLM request inside this block.

    ``dispatched_at`` records the request hook, before pool acquisition and
    connect; it does not prove a wire write or provider receipt. ``headers_at``
    records the first returned response headers and an allowlisted status,
    request ID and content type. The gap includes pool/connect waits,
    network and provider work, rather than provider latency alone.

    Keys are absent, never zero, when a hook did not fire (an open that failed
    before dispatch, or a client built without hooks). Callers must treat a
    missing key as "unknown" rather than "instant".
    """
    record: RequestTiming = {}
    token = _request_timing.set(record)
    try:
        yield record
    finally:
        _request_timing.reset(token)


async def _record_request_dispatch(request: Any) -> None:  # noqa: ARG001 — httpx hook signature
    record = _request_timing.get()
    # First write wins: ``follow_redirects`` can drive several requests through
    # one block, and the first dispatch is the one the span started measuring.
    if record is not None and "dispatched_at" not in record:
        record["dispatched_at"] = time.perf_counter()


async def _record_response_headers(response: Any) -> None:  # noqa: ARG001 — httpx hook signature
    record = _request_timing.get()
    if record is not None and "headers_at" not in record:
        record["headers_at"] = time.perf_counter()
        record["first_http_status"] = response.status_code
        request_id = response.headers.get("x-request-id")
        if request_id is not None:
            record["first_provider_request_id"] = redact_text(request_id, max_chars=512)
        content_type = response.headers.get("content-type")
        if content_type is not None:
            record["first_content_type"] = redact_text(content_type, max_chars=256)


# Providers we prewarm at startup. Keyed by LiteLLM provider prefix so a
# deployment that only talks to a subset of providers still gets the
# warm connections it needs. Each URL is a base host we can send a
# TLS-handshake-only HEAD to — we don't care about the response body.
_PROVIDER_BASE_URLS: dict[str, str] = {
    "openai": "https://api.openai.com/v1/models",
    "anthropic": "https://api.anthropic.com/v1/models",
    "xai": "https://api.x.ai/v1/models",
    "google": "https://generativelanguage.googleapis.com/v1beta/models",
    "openrouter": "https://openrouter.ai/api/v1/models",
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

# Read timeout generous enough for a long non-streaming completion;
# connect timeout tight because a connect that slow is a dead route, not
# a busy provider. Applied to the shared httpx client *and* to the
# Responses handler wrapping it, so both call paths share one policy.
_DEFAULT_TIMEOUT = 120.0
_DEFAULT_CONNECT_TIMEOUT = 10.0


_shared_client: Any | None = None
# The ``AsyncHTTPHandler`` handed to the Responses API path as
# ``client=``. Wraps ``_shared_client``; rebuilt whenever that is.
_shared_responses_client: Any | None = None
# Tracks the litellm module ``install_shared_http_client`` was wired
# against so ``close_shared_http_client`` can null its
# ``aclient_session`` without an extra import (which would also keep
# tests using fake litellm modules from polluting the real one).
_installed_litellm_module: Any | None = None


def _http2_available() -> bool:
    """Return whether optional HTTP/2 dependencies are installed."""
    return importlib.util.find_spec("h2") is not None


def _build_async_client(*, http2: bool) -> Any:
    """Construct an ``httpx.AsyncClient`` with our standard pool /
    timeout / redirect settings. Imported lazily so this module is safe
    to import in environments without httpx installed.
    """
    import httpx

    return httpx.AsyncClient(
        http2=http2,
        limits=httpx.Limits(
            max_keepalive_connections=_DEFAULT_KEEPALIVE,
            max_connections=_DEFAULT_MAX_CONNECTIONS,
            keepalive_expiry=_DEFAULT_KEEPALIVE_EXPIRY,
        ),
        timeout=httpx.Timeout(_DEFAULT_TIMEOUT, connect=_DEFAULT_CONNECT_TIMEOUT),
        follow_redirects=True,
        event_hooks={"request": [_record_request_dispatch], "response": [_record_response_headers]},
    )


def install_shared_http_client(litellm_module: Any) -> Any | None:
    """Install a shared HTTP/2-enabled ``httpx.AsyncClient`` on LiteLLM.

    LiteLLM exposes ``aclient_session`` (and ``client_session`` for
    sync) as module-level globals that callers can set to a
    preconfigured client. When set, all LiteLLM requests route through
    our client, inheriting its HTTP/2 support and connection pooling.

    Idempotent for live clients: subsequent calls return the
    already-installed client. If the previous shared client has been
    closed (the OpenAI client library's ``AsyncOpenAI.close()`` calls
    ``await self._client.aclose()`` on whatever ``http_client`` it was
    constructed with — including ours), the next install rebuilds a
    fresh httpx and clears LiteLLM's cached OpenAI clients so they
    don't keep handing out instances pointed at the dead httpx.
    """
    global _shared_client, _installed_litellm_module
    if hasattr(litellm_module, "AmazonConverseConfig"):
        from framework.billing.bedrock_exact_usage_adapter import install_bedrock_exact_usage_adapter

        install_bedrock_exact_usage_adapter()
    # Real ``httpx.AsyncClient`` exposes ``is_closed`` (False while live,
    # True after ``aclose()``). Default to False so anything without the
    # attribute (test fakes, exotic shims) is treated as live and the
    # idempotent fast path still wins.
    if _shared_client is not None and not getattr(_shared_client, "is_closed", False):
        return _shared_client

    if _shared_client is not None:
        # Previous client was closed under us. Drop LiteLLM's cached
        # ``AsyncOpenAI`` instances so the next call constructs a new
        # one against the fresh httpx; otherwise the cached instance
        # keeps returning ``RuntimeError: Cannot send a request, as
        # the client has been closed.``
        cache = getattr(litellm_module, "in_memory_llm_clients_cache", None)
        cache_dict = getattr(cache, "cache_dict", None) if cache else None
        if isinstance(cache_dict, dict):
            cache_dict.clear()
            logger.info("Cleared LiteLLM in-memory client cache after stale shared HTTP client")
        _shared_client = None

    http2_enabled = _http2_available()
    if not http2_enabled:
        logger.warning("LiteLLM shared HTTP client falling back to HTTP/1.1 because 'h2' is not installed")

    try:
        _shared_client = _build_async_client(http2=http2_enabled)
    except ImportError:
        logger.warning("LiteLLM shared HTTP client falling back to HTTP/1.1 after HTTP/2 client initialization failed")
        _shared_client = _build_async_client(http2=False)
        http2_enabled = False

    litellm_module.aclient_session = _shared_client
    _installed_litellm_module = litellm_module

    logger.info(
        f"LiteLLM shared HTTP client installed (http2={http2_enabled}, keepalive={_DEFAULT_KEEPALIVE}, "
        f"max_conn={_DEFAULT_MAX_CONNECTIONS})",
    )
    return _shared_client


def install_shared_responses_client(litellm_module: Any) -> Any | None:
    """Return the ``AsyncHTTPHandler`` the Responses API path must be
    passed as ``client=`` so it runs on the shared connection pool.

    LiteLLM's Responses handler only accepts an ``AsyncHTTPHandler``
    (``isinstance`` check in ``async_response_api_handler``) and calls it
    with request shapes ``httpx.AsyncClient`` does not offer directly
    (``post(..., stream=True)``), so the wrapper is required — but its
    ``client`` attribute, which every request method goes through, is
    replaced with the shared httpx. That makes the handler a request
    adapter over the one pool rather than a second pool.

    ``create_client`` is deliberately *not* overridden: LiteLLM calls it
    again inside ``post`` to build a throwaway single-connection client
    after a ``RemoteProtocolError``, and closes it in a ``finally``. A
    subclass that returned the shared client there would let a single
    dropped connection close the whole pool.

    Returns ``None`` only when LiteLLM no longer exposes
    ``AsyncHTTPHandler``, which leaves the Responses path on LiteLLM's own
    default client rather than failing the request.
    """
    global _shared_responses_client

    shared = install_shared_http_client(litellm_module)
    # Identity, not liveness: ``install_shared_http_client`` rebuilds the
    # httpx when the old one was closed under us, and the handler must
    # follow it rather than keep serving the dead pool.
    if _shared_responses_client is not None and _shared_responses_client.client is shared:
        return _shared_responses_client

    try:
        from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    except ImportError:
        # The caller warns, per request, with the consequence — one line at the
        # point the degraded request is actually issued rather than two here.
        return None

    import httpx

    # ``AsyncHTTPHandler.__init__`` builds an httpx client we immediately
    # discard. It costs one object and no sockets — LiteLLM's aiohttp
    # transport creates its ClientSession lazily on first request, which
    # never happens for the discarded one.
    handler = AsyncHTTPHandler(timeout=httpx.Timeout(_DEFAULT_TIMEOUT, connect=_DEFAULT_CONNECT_TIMEOUT))
    handler.client = shared
    _shared_responses_client = handler

    logger.info("LiteLLM Responses API HTTP client bound to the shared connection pool")
    return _shared_responses_client


async def _warm_single_provider(client: Any, url: str, provider: str) -> None:
    """Fire a single HEAD against a provider to establish TCP+TLS.

    We don't care about the response — a 401/403/404 is totally fine,
    it means the TLS handshake completed and the connection is in the
    pool for the next real request. We log but never raise.

    ``except Exception`` deliberately does NOT catch ``CancelledError``
    (which inherits from ``BaseException`` since Python 3.8) — when
    prewarm is cancelled at shutdown, each child task ends with
    ``CancelledError`` and ``prewarm_provider_connections``'s drain
    ``asyncio.gather(..., return_exceptions=True)`` retrieves it.
    """
    try:
        await client.head(url, timeout=5.0)
        logger.info(f"Prewarmed {provider} connection")
    except Exception as e:  # noqa: BLE001 — prewarm is best-effort
        logger.debug(f"Prewarm failed for {provider} ({url}): {e}")


async def prewarm_provider_connections(
    providers: list[str] | None = None,
    timeout_total: float = 10.0,
) -> None:
    """Issue cheap TLS-handshake-only requests to each provider so the
    connection pool is warm before the first user request lands.

    Warms both LiteLLM call paths, because both run on ``_shared_client``:
    the chat path via ``litellm.aclient_session`` and the Responses path
    via the ``AsyncHTTPHandler`` ``install_shared_responses_client``
    binds to that same httpx.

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

    selected = list(_PROVIDER_BASE_URLS) if providers is None else providers
    tasks = []
    for provider in selected:
        url = _PROVIDER_BASE_URLS.get(provider)
        if not url:
            continue
        tasks.append(asyncio.create_task(_warm_single_provider(_shared_client, url, provider)))

    if not tasks:
        return

    # Use `asyncio.timeout()` (3.11+, PEP 657 — context-manager equivalent
    # of wait_for) instead of `asyncio.wait_for(asyncio.gather(...))`.
    # `wait_for` wraps its inner awaitable in a separate _GatheringFuture
    # whose stored CancelledError is never retrieved when the outer task
    # is cancelled mid-flight — that's what produces the
    # "_GatheringFuture exception was never retrieved" warning at
    # shutdown. `asyncio.timeout()` operates directly on the awaited
    # coroutine and never creates that intermediate future.
    try:
        async with asyncio.timeout(timeout_total):
            await asyncio.gather(*tasks, return_exceptions=True)
    except asyncio.TimeoutError:
        logger.info(
            f"Provider prewarm exceeded {timeout_total:.1f}s budget; continuing startup with partial warmup",
        )
        await _cancel_and_drain(tasks)
    except asyncio.CancelledError:
        # Lifespan shutdown cancelled us mid-warmup. Cancel + drain so
        # each child's CancelledError is retrieved before we re-raise.
        await _cancel_and_drain(tasks)
        raise


async def _cancel_and_drain(tasks: list[asyncio.Task]) -> None:
    """Cancel any pending tasks and await them with ``return_exceptions=True``.

    Used by both the timeout and cancellation branches of
    ``prewarm_provider_connections`` to retrieve each task's stored
    exception (CancelledError) so it doesn't surface as an asyncio
    "exception was never retrieved" warning at GC time.
    """
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def close_shared_http_client() -> None:
    """Gracefully close the shared HTTP client at shutdown.

    Called from the lifespan ``finally`` block so worker processes don't
    leave hanging sockets. Idempotent and exception-tolerant.

    Also clears ``aclient_session`` on the litellm module that was
    wired during ``install_shared_http_client`` so any code that reads
    it after close (test harnesses, hot-reload edge cases) doesn't get
    a dead handle. The next install reattaches a fresh httpx.
    """
    global _shared_client, _shared_responses_client, _installed_litellm_module
    if _shared_client is None:
        return
    try:
        await _shared_client.aclose()
    except Exception as e:  # noqa: BLE001 — tolerate any close error
        logger.debug(f"Shared HTTP client close raised: {e}")
    finally:
        # LiteLLM caches AsyncOpenAI instances constructed with
        # ``aclient_session``. Clearing only the module-level handle is not
        # enough: a same-process restart or hot reload can otherwise retrieve
        # an AsyncOpenAI still bound to this now-closed pool.
        if _installed_litellm_module is not None:
            cache = getattr(_installed_litellm_module, "in_memory_llm_clients_cache", None)
            if cache is not None:
                try:
                    cache.flush_cache()
                    logger.info("Cleared LiteLLM in-memory client cache during shared HTTP client shutdown")
                except Exception as e:  # noqa: BLE001 — cache cleanup must not block shutdown
                    logger.debug(f"Could not clear LiteLLM in-memory client cache: {e}")
        _shared_client = None
        # The Responses handler is a wrapper over the httpx just closed;
        # dropping it here is the whole cleanup (closing it again would
        # re-close the same client).
        _shared_responses_client = None
        if _installed_litellm_module is not None:
            try:
                _installed_litellm_module.aclient_session = None
            except Exception as e:  # noqa: BLE001 — best-effort clear
                logger.debug(f"Could not clear litellm.aclient_session: {e}")
            _installed_litellm_module = None


def _reset_for_testing() -> None:
    """Test helper: drop all module state."""
    global _shared_client, _shared_responses_client, _installed_litellm_module
    _shared_client = None
    _shared_responses_client = None
    _installed_litellm_module = None
