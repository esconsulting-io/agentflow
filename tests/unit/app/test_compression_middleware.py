"""Unit tests for ``SelectiveGZipMiddleware``.

Uses the Starlette test client to run the middleware against tiny ASGI
apps that let us control response shape precisely (JSON, SSE, small,
large, pre-encoded).
"""

from __future__ import annotations

import asyncio
import gzip

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from agentflow_core.app.middleware.compression_middleware import SelectiveGZipMiddleware, _is_compressible

_LARGE_PAYLOAD = {"items": [{"id": i, "name": f"item-{i}" * 20} for i in range(200)]}


def _build_app() -> Starlette:
    async def large_json(_request):
        return JSONResponse(_LARGE_PAYLOAD)

    async def tiny_json(_request):
        return JSONResponse({"ok": True})

    async def sse_stream(_request):
        async def _gen():
            yield b"event: ping\ndata: " + (b"x" * 4000) + b"\n\n"
            yield b"event: ping\ndata: " + (b"y" * 4000) + b"\n\n"

        return StreamingResponse(_gen(), media_type="text/event-stream")

    async def preencoded(_request):
        body = gzip.compress(b"already compressed body " * 200)
        return Response(
            content=body,
            media_type="application/json",
            headers={"content-encoding": "gzip"},
        )

    async def binary_large(_request):
        return Response(
            content=b"\x00" * 5000,
            media_type="application/octet-stream",
        )

    app = Starlette(
        routes=[
            Route("/large", large_json),
            Route("/tiny", tiny_json),
            Route("/sse", sse_stream),
            Route("/preencoded", preencoded),
            Route("/binary", binary_large),
        ]
    )
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)
    return app


@pytest.fixture
def compression_client() -> TestClient:
    return TestClient(_build_app())


def test_large_json_is_gzipped(compression_client: TestClient):
    response = compression_client.get("/large", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    # requests auto-decodes; just verify the payload is intact.
    assert response.json() == _LARGE_PAYLOAD


def test_large_json_passes_through_when_client_lacks_accept_encoding(compression_client: TestClient):
    response = compression_client.get("/large", headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}


def test_tiny_json_is_not_compressed(compression_client: TestClient):
    response = compression_client.get("/tiny", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # Below the 1KB threshold — don't bother compressing.
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}


def test_sse_is_never_compressed(compression_client: TestClient):
    response = compression_client.get("/sse", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # Must NOT be compressed even though the client advertised gzip
    # support — compressing SSE adds buffering and ruins TTFT.
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}
    assert response.headers.get("content-type", "").startswith("text/event-stream")
    # The body is preserved intact (test client concatenates streamed chunks).
    assert b"event: ping" in response.content


@pytest.mark.parametrize("content_type", ["application/json", "text/csv", "text/event-stream"])
async def test_streamed_chunk_is_forwarded_before_the_producer_finishes(content_type: str):
    producer_waiting, release_tail = asyncio.Event(), asyncio.Event()
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send(
            {"type": "http.response.start", "status": 200, "headers": [(b"content-type", content_type.encode())]}
        )
        await send({"type": "http.response.body", "body": b"first-chunk\n", "more_body": True})
        producer_waiting.set()
        await release_tail.wait()
        await send({"type": "http.response.body", "body": b"final-chunk\n", "more_body": False})

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/", "headers": [(b"accept-encoding", b"gzip")]}
    serving = asyncio.create_task(SelectiveGZipMiddleware(app, minimum_size=1)(scope, receive, send))
    try:
        await producer_waiting.wait()
        assert [message["type"] for message in sent] == ["http.response.start", "http.response.body"]
        assert sent[0]["headers"] == [(b"content-type", content_type.encode())]
        assert sent[1]["body"] == b"first-chunk\n"
    finally:
        release_tail.set()
        await serving

    assert [message.get("body") for message in sent[1:]] == [b"first-chunk\n", b"final-chunk\n"]


def test_already_encoded_response_is_not_recompressed(compression_client: TestClient):
    response = compression_client.get("/preencoded", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # The responder pre-set content-encoding: gzip — middleware must
    # leave it alone (requests still decodes the original gzip body).
    assert response.headers.get("content-encoding") == "gzip"


def test_non_compressible_content_type_passes_through(compression_client: TestClient):
    response = compression_client.get("/binary", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # application/octet-stream is not in the compressible list.
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}


@pytest.mark.parametrize(
    "content_type,expected",
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ("text/plain", True),
        ("text/html", True),
        ("application/javascript", True),
        ("application/x-ndjson", True),
        ("text/event-stream", False),
        ("application/octet-stream", False),
        ("image/png", False),
        ("video/mp4", False),
        ("", False),
    ],
)
def test_is_compressible_matrix(content_type: str, expected: bool):
    assert _is_compressible(content_type) is expected
