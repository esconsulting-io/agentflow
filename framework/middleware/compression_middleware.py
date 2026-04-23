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

This middleware compresses only when *all* of the following hold:

1. Client sent ``Accept-Encoding: gzip``
2. The response is NOT ``text/event-stream``
3. The response is not already encoded (``Content-Encoding`` absent)
4. The response body is at least ``minimum_size`` bytes

Everything else passes through untouched.
"""

from __future__ import annotations

import gzip
import io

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
    """Per-request wrapper that buffers enough of the response to decide
    whether compression is worthwhile, then either forwards the original
    stream or a gzip-encoded version.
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
        self._started = False
        self._should_compress: bool | None = None
        self._gzip_buffer: io.BytesIO | None = None
        self._gzip_file: gzip.GzipFile | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._send = send
        await self.app(scope, receive, self._send_wrapper)

    async def _send_wrapper(self, message: Message) -> None:
        assert self._send is not None

        if message["type"] == "http.response.start":
            # Defer forwarding the headers until we see the first body chunk
            # so we know whether to compress, and if so, how to rewrite
            # Content-Length / Content-Encoding.
            self._initial_message = message
            return

        if message["type"] != "http.response.body":
            await self._send(message)
            return

        if self._initial_message is None:
            # No start message? Pass through unchanged — shouldn't happen
            # in a well-formed ASGI conversation but tolerate gracefully.
            await self._send(message)
            return

        if self._should_compress is None:
            self._should_compress = _decide_compress(
                self._initial_message,
                body=message.get("body", b""),
                more_body=bool(message.get("more_body", False)),
                minimum_size=self.minimum_size,
            )

        if not self._should_compress:
            await self._flush_initial()
            await self._send(message)
            return

        # Compress path: lazily spin up the gzip file backed by a BytesIO
        # buffer. For streaming responses we flush after each body chunk so
        # bytes make it to the client without waiting for EOF.
        if self._gzip_buffer is None:
            self._gzip_buffer = io.BytesIO()
            self._gzip_file = gzip.GzipFile(
                mode="wb",
                fileobj=self._gzip_buffer,
                compresslevel=self.compresslevel,
            )

        body = message.get("body", b"")
        more_body = bool(message.get("more_body", False))

        assert self._gzip_file is not None
        if body:
            self._gzip_file.write(body)
        if not more_body:
            # Final chunk: close() writes the gzip trailer.
            self._gzip_file.close()
        else:
            # Streaming chunk: flush() forces deflate to emit whatever it
            # has buffered so far. Without this, ``getvalue()`` below can
            # return empty/incomplete bytes for intermediate chunks
            # because ``gzip.GzipFile`` holds data in its internal deflate
            # buffer until either a flush or close.
            self._gzip_file.flush()

        compressed_chunk = self._gzip_buffer.getvalue()
        # Reset the buffer so we accumulate only *new* compressed bytes on
        # the next chunk.
        self._gzip_buffer.seek(0)
        self._gzip_buffer.truncate()

        if not self._started:
            self._started = True
            start = dict(self._initial_message)
            headers = MutableHeaders(raw=list(start["headers"]))
            headers["content-encoding"] = "gzip"
            headers.append("vary", "Accept-Encoding")
            if not more_body:
                # We know the full compressed size — set it explicitly so
                # downstream intermediaries don't have to chunk-encode.
                headers["content-length"] = str(len(compressed_chunk))
            else:
                # Streaming: length is unknown, must be chunked.
                headers.__delitem__("content-length") if "content-length" in headers else None
            start["headers"] = headers.raw
            await self._send(start)

        await self._send(
            {
                "type": "http.response.body",
                "body": compressed_chunk,
                "more_body": more_body,
            }
        )

    async def _flush_initial(self) -> None:
        """Forward the buffered start message unchanged (non-compressed path)."""
        assert self._send is not None
        if self._started:
            return
        self._started = True
        if self._initial_message is not None:
            await self._send(self._initial_message)


def _decide_compress(
    start_message: Message,
    *,
    body: bytes,
    more_body: bool,
    minimum_size: int,
) -> bool:
    """Return True when the response should be gzip-compressed.

    Rules:
    - Skip if ``Content-Encoding`` already set (e.g. brotli from a
      downstream service, or gzip applied manually).
    - Skip if ``Content-Type`` is ``text/event-stream`` (SSE).
    - Skip if the full body is smaller than ``minimum_size`` bytes AND
      this is the final chunk — short responses don't benefit from
      compression.
    - For streaming responses (more_body=True), compress if the
      content-type is compressible even if the first chunk is small,
      because the full stream may still be large.
    """
    headers = Headers(raw=start_message["headers"])

    if "content-encoding" in headers:
        return False

    content_type = headers.get("content-type", "").lower()
    if "text/event-stream" in content_type:
        return False
    if not _is_compressible(content_type):
        return False

    # If we already know the full content-length is below the threshold,
    # skip compression — the gzip header overhead beats the savings.
    content_length = headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) < minimum_size:
                return False
        except ValueError:
            pass
    elif not more_body and len(body) < minimum_size:
        # No content-length and single-chunk body: use the chunk size.
        return False

    return True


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

    ``text/event-stream`` is handled separately in the caller so we
    don't have to special-case it here.
    """
    if not content_type:
        return False
    return any(content_type.startswith(prefix) for prefix in _COMPRESSIBLE_PREFIXES)


# Re-export a small helper that tests and callers can use to check
# whether a given Content-Type would be compressed by this middleware.
__all__ = ["SelectiveGZipMiddleware", "_is_compressible"]
