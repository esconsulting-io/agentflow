"""Configurable request body size guard.

This middleware rejects oversized HTTP request bodies before endpoint code
attempts to parse JSON, multipart uploads, or streaming bodies. It keeps a
legacy ``detail`` field for FastAPI/client compatibility while also returning
stable AgentFlow error fields.
"""

from __future__ import annotations

import json
import os
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from framework.logging.enhanced_logger import request_id_var

# Keep this above endpoint file-size caps so multipart metadata does not make a
# valid max-size upload fail before the route-level file validator runs. The
# KB upload validator allows 100MB per file (framework.knowledge.upload_staging
# MAX_FILE_SIZE); a default below that made the documented per-file limit
# unreachable — every upload over the body cap died here with a different
# error shape before the file validator ever ran. 104MB = 100MB file + slack
# for multipart boundaries and form fields. Operators can lower it via
# AGENTFLOW_MAX_REQUEST_BODY_BYTES.
DEFAULT_MAX_REQUEST_BODY_BYTES = 104 * 1024 * 1024
MAX_REQUEST_BODY_BYTES_ENV = "AGENTFLOW_MAX_REQUEST_BODY_BYTES"


class RequestBodyTooLargeError(Exception):
    """Raised internally when a streaming body exceeds the configured cap."""


def get_max_request_body_bytes() -> int:
    """Return the configured request body limit in bytes.

    ``0`` disables the guard. Invalid or negative values fail at startup so
    operators discover configuration mistakes before serving traffic.
    """
    raw = os.getenv(MAX_REQUEST_BODY_BYTES_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_MAX_REQUEST_BODY_BYTES
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{MAX_REQUEST_BODY_BYTES_ENV} must be an integer byte count") from exc
    if value < 0:
        raise RuntimeError(f"{MAX_REQUEST_BODY_BYTES_ENV} must be >= 0")
    return value


class RequestSizeLimitMiddleware:
    """ASGI middleware that rejects oversized request bodies with HTTP 413."""

    def __init__(self, app: ASGIApp, *, max_body_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # This is the outermost of {size-limit, tracing}, so it is the single
        # source that creates/sets request_id_var. TracingMiddleware adopts
        # this value, which is also what a 413 from this guard reports.
        request_id = request_id_from_headers(scope) or str(uuid.uuid4())
        token = request_id_var.set(request_id)
        try:
            await self._guard(scope, receive, send, request_id=request_id)
        finally:
            request_id_var.reset(token)

    async def _guard(self, scope: Scope, receive: Receive, send: Send, *, request_id: str) -> None:
        if self.max_body_bytes <= 0:
            await self.app(scope, receive, send)
            return

        content_length = _content_length(scope)
        if content_length is not None and content_length > self.max_body_bytes:
            await _send_oversized_response(send, request_id=request_id, max_body_bytes=self.max_body_bytes)
            return

        bytes_seen = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal bytes_seen
            message = await receive()
            if message["type"] == "http.request":
                body = message.get("body", b"")
                bytes_seen += len(body)
                if bytes_seen > self.max_body_bytes:
                    raise RequestBodyTooLargeError
            return message

        async def send_wrapper(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, send_wrapper)
        except RequestBodyTooLargeError:
            if response_started:
                raise
            await _send_oversized_response(send, request_id=request_id, max_body_bytes=self.max_body_bytes)


def request_id_from_headers(scope: Scope) -> str | None:
    """Return the ``X-Request-ID`` request header value, or ``None``.

    Shared with ``TracingMiddleware``: this module owns request-id creation,
    so the header lookup that seeds it lives here as the single source.
    """
    for name, value in scope.get("headers", []):
        if name.lower() == b"x-request-id":
            decoded = value.decode("latin-1").strip()
            if decoded:
                return decoded
    return None


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name.lower() != b"content-length":
            continue
        try:
            return int(value.decode("latin-1"))
        except ValueError:
            return None
    return None


async def _send_oversized_response(send: Send, *, request_id: str, max_body_bytes: int) -> None:
    detail = f"Request body exceeds the configured {max_body_bytes} byte limit."
    body = json.dumps(
        {
            "detail": detail,
            "code": "request_too_large",
            "message": detail,
            "request_id": request_id,
            "details": {"max_body_bytes": max_body_bytes},
        }
    ).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"x-request-id", request_id.encode("latin-1", errors="ignore")),
    ]
    await send({"type": "http.response.start", "status": 413, "headers": headers})
    await send({"type": "http.response.body", "body": body})
