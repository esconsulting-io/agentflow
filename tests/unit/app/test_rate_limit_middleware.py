from __future__ import annotations

import base64
import json

import pytest
from starlette.requests import Request

from app.middleware import rate_limit
from app.middleware.rate_limit import (
    HeavyRouteRateLimitMiddleware,
    _bucket_identity,
    _route_template,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _bearer(payload: dict[str, object]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    return f"header.{encoded}.signature"


def _request(headers: dict[str, str], *, client_ip: str | None = "203.0.113.7") -> Request:
    raw_headers = [(key.lower().encode("ascii"), value.encode("ascii")) for key, value in headers.items()]
    scope: dict[str, object] = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/batches",
        "headers": raw_headers,
    }
    if client_ip is not None:
        scope["client"] = (client_ip, 12345)
    return Request(scope)


@pytest.mark.asyncio
async def test_bucket_identity_uses_verified_tenant(monkeypatch):
    async def _verified(_request, _token: str) -> str | None:
        return "tenant-real"

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)
    request = _request({"authorization": f"Bearer {_bearer({'tenant': 'tenant-real'})}"})

    assert await _bucket_identity(request) == "tenant:tenant-real"


@pytest.mark.asyncio
async def test_forged_token_claim_falls_back_to_client_ip(monkeypatch):
    # An attacker rotating an unsigned/forged tenant claim must NOT mint a fresh
    # bucket: the verifier rejects it and we bucket on the connection peer IP.
    async def _verified(_request, _token: str) -> str | None:
        return None

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)

    forged_a = _request({"authorization": f"Bearer {_bearer({'tenant': 'spoof-a'})}"})
    forged_b = _request({"authorization": f"Bearer {_bearer({'tenant': 'spoof-b'})}"})

    identity_a = await _bucket_identity(forged_a)
    identity_b = await _bucket_identity(forged_b)

    assert identity_a == "ip:203.0.113.7"
    assert identity_a == identity_b


@pytest.mark.asyncio
async def test_spoofable_tenant_header_is_ignored(monkeypatch):
    async def _verified(_request, _token: str) -> str | None:
        return None

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)

    request = _request(
        {"x-agentflow-tenant": "tenant-header", "snc-tenant": "tenant-header", "x-tenant-name": "other-header"}
    )

    assert await _bucket_identity(request) == "ip:203.0.113.7"


@pytest.mark.asyncio
async def test_bucket_identity_anonymous_without_client(monkeypatch):
    async def _verified(_request, _token: str) -> str | None:
        return None

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)

    request = _request({}, client_ip=None)

    assert await _bucket_identity(request) == "anonymous"


def test_route_template_matches_heavy_routes_only():
    assert _route_template("POST", "/api/v1/batches") == "/api/v1/batches"
    assert _route_template("POST", "/api/v1/llm/config/test-key") == "/api/v1/llm/config/test-key"
    assert _route_template("POST", "/api/v1/mcp-servers/server-123/test") == "/api/v1/mcp-servers/{mcp_server_id}/test"
    assert _route_template("GET", "/api/v1/batches") is None


@pytest.mark.asyncio
async def test_forged_claim_rotation_shares_one_bucket_and_throttles(monkeypatch):
    # End-to-end: a client rotating forged tenant claims per request hits a
    # single IP-keyed bucket, so the throttle trips on the second request.
    counts: dict[str, int] = {}

    class CountingRedis:
        async def incr(self, key: str) -> int:
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

        async def expire(self, _key: str, _ttl: int) -> None:
            return None

    async def _get_shared_redis() -> CountingRedis:
        return CountingRedis()

    async def _verified(_request, _token: str) -> str | None:
        return None

    monkeypatch.setattr(rate_limit, "get_shared_redis", _get_shared_redis)
    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)

    statuses: list[int] = []

    async def _app(scope, receive, send):
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def _receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    middleware = HeavyRouteRateLimitMiddleware(_app, limit_per_minute=1)

    for spoofed in ("spoof-a", "spoof-b"):
        sent: list[dict[str, object]] = []

        async def _send(message, _sent=sent):
            _sent.append(message)

        await middleware(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/v1/batches",
                "client": ("203.0.113.7", 12345),
                "headers": [(b"authorization", f"Bearer {_bearer({'tenant': spoofed})}".encode("ascii"))],
            },
            _receive,
            _send,
        )
        statuses.append(int(sent[0]["status"]))

    # Both forged-claim requests collapse onto one IP bucket; second is throttled.
    assert len(counts) == 1
    assert statuses == [204, 429]


@pytest.mark.asyncio
async def test_rate_limit_redis_failure_emits_fail_open_metric(monkeypatch):
    calls: list[tuple[str, list[str] | None]] = []
    app_called = False

    class FailingRedis:
        async def incr(self, _key: str) -> int:
            raise RuntimeError("redis down")

    async def _get_shared_redis() -> FailingRedis:
        return FailingRedis()

    async def _verified(_request, _token: str) -> str | None:
        return None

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
    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)
    monkeypatch.setattr(rate_limit, "safe_increment", lambda metric, tags=None: calls.append((metric, tags)))

    middleware = HeavyRouteRateLimitMiddleware(_app)
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/batches",
            "client": ("203.0.113.7", 12345),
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
            ["route:_api_v1_batches", "identity:ip:203.0.113.7", "reason:redis_error"],
        )
    ]
