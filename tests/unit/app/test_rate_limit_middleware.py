from __future__ import annotations

import base64
import json

import pytest
from starlette.requests import Request

from app.middleware import rate_limit
from app.middleware.rate_limit import (
    HeavyRouteRateLimitMiddleware,
    _decode_jwt_payload,
    _route_template,
    _tenant_from_request,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _bearer(payload: dict[str, object]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"header.{encoded}.signature"


def _request(headers: dict[str, str]) -> Request:
    raw_headers = [(key.lower().encode("ascii"), value.encode("ascii")) for key, value in headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/api/v1/batches", "headers": raw_headers})


def test_decode_jwt_payload_returns_empty_for_malformed_base64():
    assert _decode_jwt_payload("header.a.signature") == {}


def test_tenant_from_request_uses_namespaced_token_claim(monkeypatch):
    monkeypatch.delenv("DEV_TENANT_NAME", raising=False)
    request = _request({"authorization": f"Bearer {_bearer({'https://syncly.us/tenant': 'tenant-a'})}"})

    assert _tenant_from_request(request) == "tenant-a"


def test_tenant_from_request_prefers_token_claim_over_tenant_header(monkeypatch):
    monkeypatch.delenv("DEV_TENANT_NAME", raising=False)
    request = _request(
        {
            "snc-tenant": "tenant-header",
            "authorization": f"Bearer {_bearer({'tenant': 'tenant-token'})}",
        }
    )

    assert _tenant_from_request(request) == "tenant-token"


def test_tenant_from_request_uses_explicit_tenant_header_without_token_claim(monkeypatch):
    monkeypatch.delenv("DEV_TENANT_NAME", raising=False)
    request = _request(
        {
            "snc-tenant": "tenant-header",
            "authorization": f"Bearer {_bearer({'sub': 'machine-client@clients'})}",
        }
    )

    assert _tenant_from_request(request) == "tenant-header"


def test_route_template_matches_heavy_routes_only():
    assert _route_template("POST", "/api/v1/batches") == "/api/v1/batches"
    assert (
        _route_template("POST", "/api/v1/mcp/servers/server-123/discover") == "/api/v1/mcp/servers/{server_id}/discover"
    )
    assert _route_template("GET", "/api/v1/batches") is None


@pytest.mark.asyncio
async def test_rate_limit_redis_failure_emits_fail_open_metric(monkeypatch):
    calls: list[tuple[str, list[str] | None]] = []
    app_called = False

    class FailingRedis:
        async def incr(self, _key: str) -> int:
            raise RuntimeError("redis down")

    async def _get_shared_redis() -> FailingRedis:
        return FailingRedis()

    async def _app(scope, receive, send):
        nonlocal app_called
        app_called = True
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict[str, object]] = []

    async def _send(message):
        sent.append(message)

    monkeypatch.setattr(rate_limit, "get_shared_redis", _get_shared_redis)
    monkeypatch.setattr(rate_limit, "safe_increment", lambda metric, tags=None: calls.append((metric, tags)))

    middleware = HeavyRouteRateLimitMiddleware(_app)
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/batches",
            "headers": [(b"snc-tenant", b"tenant-a")],
        },
        _receive,
        _send,
    )

    assert app_called is True
    assert sent[0]["status"] == 204
    assert calls == [
        (
            "request_rate_limit.fail_open",
            ["route:_api_v1_batches", "tenant:tenant-a", "reason:redis_error"],
        )
    ]
