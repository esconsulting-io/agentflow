"""Selective gzip compression that skips streaming and sensitive content.

Purpose
-------

FastAPI's default setup ships no compression — every JSON response leaves
the server uncompressed, which is wasteful for endpoints that return large
blobs (``/api/v1/models``, ``/api/v1/agents``, settings fetches, batch
status pulls).
Starlette's built-in ``GZipMiddleware`` would solve this but doesn't let
us opt streaming endpoints out, and compressing Server-Sent Events is a
bad idea:

- Gzip's deflate buffers until it has enough data to emit a compressed
  chunk, introducing tens-to-hundreds of milliseconds of latency before
  the first token reaches the client — directly regressing TTFT.
- Some intermediate proxies re-buffer compressed streams, nullifying the
  ``X-Accel-Buffering: no`` hints we set on SSE responses.
- Compressing each ~50-200 byte SSE event yields near-zero savings but
  forces a compressor flush per event, which is CPU overhead for no win.

SSE and other non-compressible content types pass straight through without
buffering. Compressible responses are buffered only while they remain a
single-body response; any response that emits ``more_body=True`` is treated
as streaming passthrough so the middleware never buffers an unbounded body.

This middleware compresses only when *all* of the following hold:

1. Client sent ``Accept-Encoding: gzip``
2. The response is NOT ``text/event-stream``
3. The response is not already encoded (``Content-Encoding`` absent)
4. The response body is at least ``minimum_size`` bytes
"""

from __future__ import annotations

import gzip

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_DEFAULT_MINIMUM_SIZE = 1024  # 1KB — compression overhead dominates below this


class SelectiveGZipMiddleware:
    """ASGI middleware that compresses large non-streaming responses.

    Unlike ``starlette.middleware.gzip.GZipMiddleware`` this never
    compresses ``text/event-stream`` responses, even when the client
    advertises gzip support.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        minimum_size: int = _DEFAULT_MINIMUM_SIZE,
        compresslevel: int = 5,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        accept_encoding = request_headers.get("accept-encoding", "")
        if "gzip" not in accept_encoding.lower():
            await self.app(scope, receive, send)
            return

        responder = _GZipResponder(
            self.app,
            minimum_size=self.minimum_size,
            compresslevel=self.compresslevel,
        )
        await responder(scope, receive, send)


class _GZipResponder:
    """Per-request wrapper.

    The compress decision is made from the ``http.response.start`` headers
    (content-type / content-encoding). Non-compressible responses —
    including ``text/event-stream`` — are forwarded chunk-for-chunk with
    zero buffering so SSE keeps streaming. Compressible single-body
    responses are buffered and emitted as a single gzip-encoded body; any
    multi-chunk response is passed through unchanged.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        minimum_size: int,
        compresslevel: int,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self._send: Send | None = None
        self._initial_message: Message | None = None
        self._compressible: bool = False
        self._buffer: bytearray = bytearray()
        self._streaming_passthrough: bool = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._send = send
        await self.app(scope, receive, self._send_wrapper)

    async def _send_wrapper(self, message: Message) -> None:
        assert self._send is not None

        if message["type"] == "http.response.start":
            # Decide up front from the declared headers. Streaming responses
            # are all SSE here, so a content-type check is sufficient to keep
            # them out of the buffer.
            self._initial_message = message
            self._compressible = _content_type_is_compressible(message)
            if not self._compressible:
                await self._send(message)
            return

        if message["type"] != "http.response.body":
            await self._send(message)
            return

        if not self._compressible or self._initial_message is None:
            # Non-compressible (incl. SSE) or malformed conversation: forward
            # the chunk untouched without buffering.
            await self._send(message)
            return

        if self._streaming_passthrough:
            await self._send(message)
            return

        if message.get("more_body", False):
            self._streaming_passthrough = True
            await self._send(self._initial_message)
            await self._send(message)
            return

        self._buffer.extend(message.get("body", b""))

        body = bytes(self._buffer)
        if len(body) < self.minimum_size:
            # Too small to be worth compressing — forward the original
            # start headers and the buffered body verbatim.
            await self._send(self._initial_message)
            await self._send({"type": "http.response.body", "body": body, "more_body": False})
            return

        compressed = gzip.compress(body, compresslevel=self.compresslevel)
        start = dict(self._initial_message)
        headers = MutableHeaders(raw=list(start["headers"]))
        headers["content-encoding"] = "gzip"
        headers["content-length"] = str(len(compressed))
        headers.append("vary", "Accept-Encoding")
        start["headers"] = headers.raw
        await self._send(start)
        await self._send({"type": "http.response.body", "body": compressed, "more_body": False})


def _content_type_is_compressible(start_message: Message) -> bool:
    """Return True when the response declared in ``start_message`` is worth
    buffering and gzipping.

    Skipped when ``Content-Encoding`` is already set (e.g. brotli from a
    downstream service, or gzip applied manually) or when the content type
    is not in the compressible set — which excludes ``text/event-stream``.
    """
    headers = Headers(raw=start_message["headers"])
    if "content-encoding" in headers:
        return False
    return _is_compressible(headers.get("content-type", "").lower())


_COMPRESSIBLE_PREFIXES: tuple[str, ...] = (
    "application/json",
    "application/javascript",
    "application/xml",
    "application/graphql",
    "application/x-ndjson",
    "text/",
)


def _is_compressible(content_type: str) -> bool:
    """Return True when the given Content-Type is worth compressing.

    ``text/event-stream`` shares the ``text/`` prefix, so it is excluded
    explicitly here.
    """
    if not content_type:
        return False
    if content_type.startswith("text/event-stream"):
        return False
    return any(content_type.startswith(prefix) for prefix in _COMPRESSIBLE_PREFIXES)


# Re-export a small helper that tests and callers can use to check
# whether a given Content-Type would be compressed by this middleware.
__all__ = ["SelectiveGZipMiddleware", "_is_compressible"]
