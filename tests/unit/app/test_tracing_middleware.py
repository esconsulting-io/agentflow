"""Tests for the pure-ASGI ``TracingMiddleware`` and the single-source
request-id contract it shares with ``RequestSizeLimitMiddleware``.

These run the real middlewares against tiny Starlette/ASGI apps:

- An SSE response must stream incrementally through the middleware: each
  upstream ``http.response.body`` message is forwarded as its own ``send``
  call with ``more_body`` preserved (no buffering / rendezvous relay).
- The ``X-Request-ID`` response header is injected.
- A 413 from the size guard and a normal response carry the *same*
  request id when the two middlewares are stacked as in ``app.asgi``
  (regression for the request-id ownership fix, audit H18).
- ``request_id_var`` is reset after the request so it never leaks.
- The active Datadog span is tagged with ``request_id`` via the real
  ``framework.observability.tracing`` path.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from agentflow_core.app.middleware import tracing_middleware
from agentflow_core.app.middleware.request_size_limit import RequestSizeLimitMiddleware
from agentflow_core.app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY, TracingMiddleware
from agentflow_core.logging.enhanced_logger import request_id_var
from agentflow_core.observability import tracing

_SSE_CHUNKS = [
    b"event: token\ndata: first\n\n",
    b"event: token\ndata: second\n\n",
    b"event: token\ndata: third\n\n",
]


class _RecordingSpan:
    def __init__(self) -> None:
        self.tags: dict[str, Any] = {}

    def set_tag(self, key: str, value: Any) -> None:
        self.tags[key] = value

    def set_tags(self, tags: dict[str, Any]) -> None:
        self.tags.update(tags)


class _RecordingTracer:
    """Stand-in for ``ddtrace.tracer``; ``current_span`` returns one span."""

    def __init__(self) -> None:
        self.span = _RecordingSpan()

    def current_span(self) -> _RecordingSpan:
        return self.span


@pytest.fixture
def recording_tracer(monkeypatch: pytest.MonkeyPatch) -> _RecordingTracer:
    tracer = _RecordingTracer()
    monkeypatch.setattr(tracing, "observability_backend", lambda: SimpleNamespace(tracer=tracer))
    return tracer


def _build_stacked_app(*, max_body_bytes: int = 16 * 1024 * 1024) -> Starlette:
    """Mirror app.asgi: RequestSizeLimit (outer) wraps Tracing (inner)."""

    async def echo_request_id(request: Request) -> JSONResponse:
        return JSONResponse({"request_id": request_id_var.get(None)})

    async def sse(_request: Request) -> StreamingResponse:
        async def _gen():
            for chunk in _SSE_CHUNKS:
                yield chunk

        return StreamingResponse(_gen(), media_type="text/event-stream")

    app = Starlette(
        routes=[
            Route("/echo", echo_request_id, methods=["POST"]),
            Route("/sse", sse),
        ]
    )
    # add_middleware stacks last-added outermost, so Tracing is added
    # first (inner) and RequestSizeLimit second (outer) — the same
    # outer->inner order app.asgi builds.
    app.add_middleware(TracingMiddleware)
    app.add_middleware(RequestSizeLimitMiddleware, max_body_bytes=max_body_bytes)
    return app


@pytest.fixture
def tracing_client() -> TestClient:
    return TestClient(_build_stacked_app(max_body_bytes=8))


def test_response_carries_request_id_header(tracing_client: TestClient):
    response = tracing_client.post("/echo", content=b"{}")

    assert response.status_code == 200
    rid = response.headers["X-Request-ID"]
    assert rid
    # The header value is the same id the contextvar exposed to the route.
    assert response.json() == {"request_id": rid}


def test_incoming_request_id_header_is_honored(tracing_client: TestClient):
    response = tracing_client.post("/echo", content=b"{}", headers={"X-Request-ID": "trace-abc"})

    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "trace-abc"
    assert response.json() == {"request_id": "trace-abc"}


def test_413_and_normal_response_share_one_request_id_source(tracing_client: TestClient):
    """A 413 from the size guard and a 200 must report the SAME id the
    client supplied — request-id creation is single-source (audit H18).
    """
    too_big = tracing_client.post("/echo", content=b"way too large", headers={"X-Request-ID": "rid-1"})
    assert too_big.status_code == 413
    body = too_big.json()
    assert body["request_id"] == "rid-1"
    assert too_big.headers["X-Request-ID"] == "rid-1"

    ok = tracing_client.post("/echo", content=b"{}", headers={"X-Request-ID": "rid-1"})
    assert ok.status_code == 200
    assert ok.json() == {"request_id": "rid-1"}
    assert ok.headers["X-Request-ID"] == "rid-1"


def test_413_without_client_header_still_correlates_with_trace():
    """When the client sends no X-Request-ID, the size guard generates
    one and the trace adopts the SAME value (not a second uuid).
    """
    captured: dict[str, str | None] = {}

    async def capture(_request: Request) -> JSONResponse:
        captured["route"] = request_id_var.get(None)
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/x", capture, methods=["POST"])])
    app.add_middleware(TracingMiddleware)
    app.add_middleware(RequestSizeLimitMiddleware, max_body_bytes=4)
    client = TestClient(app)

    big = client.post("/x", content=b"123456789")
    assert big.status_code == 413
    generated = big.json()["request_id"]
    assert generated
    assert big.headers["X-Request-ID"] == generated

    small = client.post("/x", content=b"12")
    assert small.status_code == 200
    # Route saw exactly the id the response header advertised — one source.
    assert captured["route"] == small.headers["X-Request-ID"]


async def test_request_received_timestamp_is_stamped_before_endpoint_body_read(monkeypatch):
    captured: dict[str, float] = {}
    monkeypatch.setattr(tracing_middleware.time, "perf_counter", lambda: 1234.5)

    async def endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        captured["received_at"] = scope[REQUEST_RECEIVED_AT_SCOPE_KEY]
        request = Request(scope, receive)
        await request.body()
        response = JSONResponse({"ok": True})
        await response(scope, receive, send)

    middleware = TracingMiddleware(endpoint)
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware(
        {"type": "http", "method": "POST", "path": "/chat", "headers": []},
        receive,
        send,
    )

    assert captured["received_at"] == 1234.5


async def test_sse_streams_incrementally_through_middleware():
    """Each upstream body chunk must be forwarded as its own ``send`` with
    ``more_body`` preserved. A buffering/relay middleware would coalesce
    chunks or drop ``more_body``, regressing time-to-first-token.
    """

    async def sse_app(scope: Scope, receive: Receive, send: Send) -> None:
        async def _gen():
            for chunk in _SSE_CHUNKS:
                yield chunk

        response = StreamingResponse(_gen(), media_type="text/event-stream")
        await response(scope, receive, send)

    middleware = TracingMiddleware(sse_app)

    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    # asgi spec_version >= 2.4 makes StreamingResponse stream to completion
    # without spawning a disconnect-listener task (what uvicorn provides in
    # production). The middleware forwards scope untouched, so this is the
    # real streaming path — each chunk is its own send, none coalesced.
    await middleware(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "method": "GET",
            "path": "/sse",
            "headers": [(b"x-request-id", b"sse-rid")],
        },
        receive,
        send,
    )

    start = sent[0]
    assert start["type"] == "http.response.start"
    header_map = dict(start["headers"])
    assert header_map[b"x-request-id"] == b"sse-rid"
    # Starlette appends "; charset=utf-8" — match the media type prefix.
    assert header_map[b"content-type"].startswith(b"text/event-stream")

    body_messages = [m for m in sent if m["type"] == "http.response.body"]
    # One body message per generator chunk — NOT a single coalesced blob.
    payload_chunks = [m["body"] for m in body_messages if m.get("body")]
    assert payload_chunks == _SSE_CHUNKS
    # Every chunk before the last keeps the stream open.
    streaming_messages = [m for m in body_messages if m.get("body")]
    assert all(m.get("more_body") for m in streaming_messages[:-1])

    # contextvar must not leak past the request.
    assert request_id_var.get(None) is None


async def test_span_is_tagged_with_request_id(recording_tracer: _RecordingTracer):
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"ok": True})
        await response(scope, receive, send)

    middleware = TracingMiddleware(app)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: Message) -> None:
        return None

    await middleware(
        {"type": "http", "method": "GET", "path": "/", "headers": [(b"x-request-id", b"span-rid")]},
        receive,
        send,
    )

    assert recording_tracer.span.tags["request_id"] == "span-rid"


async def test_non_http_scope_passes_through_untouched():
    seen: list[str] = []

    async def app(scope: Scope, _receive: Receive, _send: Send) -> None:
        seen.append(scope["type"])

    middleware = TracingMiddleware(app)

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(_message: Message) -> None:
        return None

    await middleware({"type": "lifespan"}, receive, send)

    assert seen == ["lifespan"]
    assert request_id_var.get(None) is None
