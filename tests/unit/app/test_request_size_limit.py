from __future__ import annotations

import json

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message, Scope

from agentflow_core.app.middleware.request_size_limit import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    RequestSizeLimitMiddleware,
    get_max_request_body_bytes,
)
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


async def _echo_size(request: Request) -> JSONResponse:
    body = await request.body()
    return JSONResponse({"size": len(body)})


def _build_app(max_body_bytes: int) -> Starlette:
    app = Starlette(routes=[Route("/echo", _echo_size, methods=["POST"])])
    app.add_middleware(RequestSizeLimitMiddleware, max_body_bytes=max_body_bytes)
    return app


def test_content_length_over_limit_returns_413_with_stable_error_body():
    client = TestClient(_build_app(max_body_bytes=4))

    response = client.post("/echo", content=b"12345", headers={"X-Request-ID": "req-too-big"})

    assert response.status_code == 413
    assert response.headers["X-Request-ID"] == "req-too-big"
    body = response.json()
    assert body["detail"] == "Request body exceeds the configured 4 byte limit."
    assert body["code"] == "request_too_large"
    assert body["message"] == body["detail"]
    assert body["request_id"] == "req-too-big"
    assert body["details"] == {"max_body_bytes": 4}


def test_body_under_limit_reaches_endpoint():
    client = TestClient(_build_app(max_body_bytes=5))

    response = client.post("/echo", content=b"12345")

    assert response.status_code == 200
    assert response.json() == {"size": 5}


async def test_streaming_body_without_content_length_is_counted():
    async def app(scope: Scope, receive, send) -> None:
        request = Request(scope, receive=receive)
        await request.body()
        response = JSONResponse({"ok": True})
        await response(scope, receive, send)

    middleware = RequestSizeLimitMiddleware(app, max_body_bytes=4)
    received = [
        {"type": "http.request", "body": b"123", "more_body": True},
        {"type": "http.request", "body": b"45", "more_body": False},
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        return received.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/echo",
            "headers": [(b"x-request-id", b"req-stream-too-big")],
        },
        receive,
        send,
    )

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    body = json.loads(sent[1]["body"])
    assert body["code"] == "request_too_large"
    assert body["request_id"] == "req-stream-too-big"


def test_size_limit_can_be_disabled():
    client = TestClient(_build_app(max_body_bytes=0))

    response = client.post("/echo", content=b"12345")

    assert response.status_code == 200
    assert response.json() == {"size": 5}


def test_get_max_request_body_bytes_rejects_invalid_config(monkeypatch):

    with pytest.raises(ValueError, match="AGENTFLOW_MAX_REQUEST_BODY_BYTES"):
        configure_process_settings(monkeypatch, AGENTFLOW_MAX_REQUEST_BODY_BYTES="nope")


def test_get_max_request_body_bytes_accepts_zero_as_disabled(monkeypatch):
    configure_process_settings(monkeypatch, AGENTFLOW_MAX_REQUEST_BODY_BYTES="0")

    assert get_max_request_body_bytes() == 0


def test_default_body_limit_is_production_safe(monkeypatch):
    reset_process_settings(monkeypatch, "AGENTFLOW_MAX_REQUEST_BODY_BYTES")

    assert get_max_request_body_bytes() == DEFAULT_MAX_REQUEST_BODY_BYTES
    assert DEFAULT_MAX_REQUEST_BODY_BYTES == 104 * 1024 * 1024


def test_default_body_limit_admits_the_documented_per_file_upload_cap():
    """The middleware's contract: the body cap must sit above the per-file
    upload validator's limit, or the documented 100MB file limit is dead code
    and oversized uploads die with the wrong error shape."""
    from agentflow_core.knowledge.upload_staging import MAX_FILE_SIZE

    assert DEFAULT_MAX_REQUEST_BODY_BYTES > MAX_FILE_SIZE
