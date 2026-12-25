from __future__ import annotations

import asyncio
import base64
import json

import pytest
from starlette.requests import Request

from agentflow_core.app.middleware import rate_limit
from agentflow_core.app.middleware.rate_limit import (
    HeavyRouteRateLimitMiddleware,
    _bucket_identity,
)
from tests.fixtures.redis_scripts import RegisteredScriptRedis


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


async def test_bucket_identity_uses_verified_tenant(monkeypatch):
    async def _verified(_request, _token: str) -> str | None:
        return "tenant-real"

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)
    request = _request({"authorization": f"Bearer {_bearer({'tenant': 'tenant-real'})}"})

    assert await _bucket_identity(request) == "tenant:tenant-real"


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


async def test_spoofable_tenant_header_is_ignored(monkeypatch):
    async def _verified(_request, _token: str) -> str | None:
        return None

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)

    request = _request(
        {"x-agentflow-tenant": "tenant-header", "snc-tenant": "tenant-header", "x-tenant-name": "other-header"}
    )

    assert await _bucket_identity(request) == "ip:203.0.113.7"


async def test_bucket_identity_anonymous_without_client(monkeypatch):
    async def _verified(_request, _token: str) -> str | None:
        return None

    monkeypatch.setattr(rate_limit, "verified_tenant_from_token", _verified)

    request = _request({}, client_ip=None)

    assert await _bucket_identity(request) == "anonymous"


def test_costly_routes_declare_admission_on_the_mounted_api():
    from agentflow_core.app.asgi import app

    guarded = {route.path for route in HeavyRouteRateLimitMiddleware(app, routes=app.routes).routes}
    assert guarded == {
        "/api/v1/knowledge-bases",
        "/api/v1/knowledge-bases/from-url",
        "/api/v1/knowledge-bases/from-draft",
        "/api/v1/knowledge-bases/{knowledge_base_id}/refresh",
        "/api/v1/knowledge-bases/{knowledge_base_id}/reindex",
        "/api/v1/batches",
        "/api/v1/batches/upload",
        "/api/v1/batches/{batch_id}/retry-failed",
        "/api/v1/mcp-servers/{mcp_server_id}/test",
        "/api/v1/llm/config/test-key",
    }


async def test_forged_claim_rotation_shares_one_bucket_and_throttles(monkeypatch):
    # End-to-end: a client rotating forged tenant claims per request hits a
    # single IP-keyed bucket, so the throttle trips on the second request.
    counts: dict[str, int] = {}

    class CountingRedis(RegisteredScriptRedis):
        async def eval(self, _script, _keys, key: str, _ttl) -> int:
            counts[key] = counts.get(key, 0) + 1
            return counts[key]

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

    from agentflow_core.app.asgi import app

    middleware = HeavyRouteRateLimitMiddleware(_app, routes=app.routes, limit_per_minute=1)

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
    rejection = json.loads(sent[1]["body"])
    assert rejection["details"]["limit_per_minute"] == 1
    assert rejection["details"]["retry_after_seconds"] == int(dict(sent[0]["headers"])[b"retry-after"])
    assert rejection["code"] == rejection["error"] == "request_rate_limit_exceeded"


@pytest.mark.timeout(5)
@pytest.mark.parametrize("environment", ["production", "development"])
@pytest.mark.parametrize("outage", ["missing", "increment", "stalled"])
async def test_rate_limit_redis_outage_obeys_environment_policy(monkeypatch, environment, outage):
    calls: list[tuple[str, list[str] | None]] = []
    app_called = False

    class FailingRedis(RegisteredScriptRedis):
        async def eval(self, _script, _keys, _key: str, _ttl) -> int:
            if outage == "stalled":
                await asyncio.Event().wait()
            if outage == "increment":
                raise ConnectionError("redis down")
            return 1

    async def _get_shared_redis():
        return None if outage == "missing" else FailingRedis()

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

    from agentflow_core.config.settings import settings

    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    from agentflow_core.app.asgi import app

    middleware = HeavyRouteRateLimitMiddleware(_app, routes=app.routes)
    await middleware(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/batches",
            "client": ("203.0.113.7", 12345),
            "headers": [(b"snc-tenant", b"tenant-a"), (b"x-request-id", b"rate-limit-outage")],
        },
        _receive,
        _send,
    )

    if environment == "production":
        assert app_called is False
        assert sent[0]["status"] == 503
        assert (b"retry-after", b"1") in sent[0]["headers"]
        assert json.loads(sent[1]["body"]) == {
            "code": "request_rate_limit_unavailable",
            "message": "Request rate-limit coordination is temporarily unavailable.",
            "details": {"retryable": True, "retry_after_seconds": 1},
            "request_id": "rate-limit-outage",
            "retryable": True,
            "retry_after_seconds": 1,
            "detail": {
                "code": "request_rate_limit_unavailable",
                "error_code": "request_rate_limit_unavailable",
                "message": "Request rate-limit coordination is temporarily unavailable.",
                "retryable": True,
                "retry_after_seconds": 1,
            },
        }
        assert (b"x-request-id", b"rate-limit-outage") in sent[0]["headers"]
        assert calls == [("request_rate_limit.unavailable", None)]
        return
    assert app_called is True
    assert sent[0]["status"] == 204
    assert calls == [
        (
            "request_rate_limit.fail_open",
            [
                "route:_api_v1_batches",
                "identity:ip:203.0.113.7",
                f"reason:{'redis_unavailable' if outage == 'missing' else 'redis_error'}",
            ],
        )
    ]
