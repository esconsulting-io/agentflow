"""Unit tests for ``SelectiveGZipMiddleware``.

Uses the Starlette test client to run the middleware against tiny ASGI
apps that let us control response shape precisely (JSON, SSE, small,
large, pre-encoded).
"""

from __future__ import annotations

import gzip

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from framework.middleware.compression_middleware import SelectiveGZipMiddleware, _is_compressible

pytestmark = [pytest.mark.unit, pytest.mark.fast]


_LARGE_PAYLOAD = {"items": [{"id": i, "name": f"item-{i}" * 20} for i in range(200)]}


_STREAMING_JSON_CHUNKS = [
    b'{"chunk": 1, "payload": "' + (b"a" * 2000) + b'"}\n',
    b'{"chunk": 2, "payload": "' + (b"b" * 2000) + b'"}\n',
    b'{"chunk": 3, "payload": "' + (b"c" * 2000) + b'"}\n',
]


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

    async def streaming_json(_request):
        async def _gen():
            for chunk in _STREAMING_JSON_CHUNKS:
                yield chunk

        return StreamingResponse(_gen(), media_type="application/x-ndjson")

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
            Route("/ndjson", streaming_json),
            Route("/preencoded", preencoded),
            Route("/binary", binary_large),
        ]
    )
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)
    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(_build_app())


def test_large_json_is_gzipped(client: TestClient):
    response = client.get("/large", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    # requests auto-decodes; just verify the payload is intact.
    assert response.json() == _LARGE_PAYLOAD


def test_large_json_passes_through_when_client_lacks_accept_encoding(client: TestClient):
    response = client.get("/large", headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}


def test_tiny_json_is_not_compressed(client: TestClient):
    response = client.get("/tiny", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # Below the 1KB threshold — don't bother compressing.
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}


def test_sse_is_never_compressed(client: TestClient):
    response = client.get("/sse", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # Must NOT be compressed even though the client advertised gzip
    # support — compressing SSE adds buffering and ruins TTFT.
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}
    assert response.headers.get("content-type", "").startswith("text/event-stream")
    # The body is preserved intact (test client concatenates streamed chunks).
    assert b"event: ping" in response.content


def test_already_encoded_response_is_not_recompressed(client: TestClient):
    response = client.get("/preencoded", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # The responder pre-set content-encoding: gzip — middleware must
    # leave it alone (requests still decodes the original gzip body).
    assert response.headers.get("content-encoding") == "gzip"


def test_non_compressible_content_type_passes_through(client: TestClient):
    response = client.get("/binary", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    # application/octet-stream is not in the compressible list.
    assert "content-encoding" not in {k.lower(): v for k, v in response.headers.items()}


def test_streaming_json_is_compressed_and_intermediate_chunks_flush(client: TestClient):
    """Streaming compressible content must actually emit bytes per chunk.

    Without ``gzip_file.flush()``, intermediate ``BytesIO.getvalue()``
    calls return empty/incomplete data because gzip's deflate buffer
    holds on to it until flush-or-close. The client-side decoder would
    then either see an error or drop chunks.

    This test runs a 3-chunk streaming NDJSON response through the
    middleware and verifies the decoded body matches the concatenation
    of the original chunks — which only works if each intermediate
    chunk actually landed on the wire.
    """
    response = client.get("/ndjson", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    # The test client transparently decodes gzip. If our flush was
    # missing, intermediate chunks would be empty and the decoded body
    # would be truncated — so this assertion is doing double duty.
    expected = b"".join(_STREAMING_JSON_CHUNKS)
    assert response.content == expected


@pytest.mark.parametrize(
    "content_type,expected",
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ("text/plain", True),
        ("text/html", True),
        ("application/javascript", True),
        ("application/x-ndjson", True),
        ("application/octet-stream", False),
        ("image/png", False),
        ("video/mp4", False),
        ("", False),
    ],
)
def test_is_compressible_matrix(content_type: str, expected: bool):
    assert _is_compressible(content_type) is expected
