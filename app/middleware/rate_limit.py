"""Fixed-window request limiter for explicitly expensive API routes."""

from __future__ import annotations

import re
import time
from typing import Any

from fastapi.encoders import jsonable_encoder
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.middleware.auth0_middleware import verified_tenant_from_token
from config.settings import HEAVY_ROUTE_RATE_LIMIT_RPM
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.utils.redis_pool import get_shared_redis

logger = get_logger()

_WINDOW_SECONDS = 60


_HEAVY_ROUTE_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("POST", re.compile(r"^/api/v1/knowledge-bases$"), "/api/v1/knowledge-bases"),
    ("POST", re.compile(r"^/api/v1/knowledge-bases/create-from-url$"), "/api/v1/knowledge-bases/create-from-url"),
    ("POST", re.compile(r"^/api/v1/knowledge-bases/[^/]+/refresh$"), "/api/v1/knowledge-bases/{id}/refresh"),
    ("POST", re.compile(r"^/api/v1/batches$"), "/api/v1/batches"),
    ("POST", re.compile(r"^/api/v1/batches/upload$"), "/api/v1/batches/upload"),
    ("POST", re.compile(r"^/api/v1/mcp/servers/[^/]+/discover$"), "/api/v1/mcp/servers/{server_id}/discover"),
    ("POST", re.compile(r"^/api/v1/mcp/servers/[^/]+/test$"), "/api/v1/mcp/servers/{server_id}/test"),
    ("POST", re.compile(r"^/api/v1/llm/config/test-key$"), "/api/v1/llm/config/test-key"),
)


def _route_template(method: str, path: str) -> str | None:
    for route_method, pattern, template in _HEAVY_ROUTE_PATTERNS:
        if method == route_method and pattern.fullmatch(path):
            return template
    return None


def _bearer_token(request: Request) -> str | None:
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def _client_ip_key(request: Request) -> str:
    client = request.client
    host = client.host if client is not None else None
    return f"ip:{host}" if host else "anonymous"


async def _bucket_identity(request: Request) -> str:
    """Resolve the per-request rate-limit bucket key from a trusted identity.

    A tenant is only honored when it comes from a cryptographically verified
    bearer token (signature + expiry checked against the shared auth0 JWKS
    verifier). Requests without a valid token bucket on the connection peer IP,
    and IP-less connections share a single anonymous bucket. No request-supplied
    header or unverified token claim can mint a fresh bucket.
    """
    token = _bearer_token(request)
    if token is not None:
        tenant = await verified_tenant_from_token(request, token)
        if tenant:
            return f"tenant:{tenant}"
    return _client_ip_key(request)


def _key_segment(value: str) -> str:
    segment = "".join(ch if ch.isalnum() or ch in {"-", "_", ".", ":"} else "_" for ch in value.strip().lower())
    return segment or "anonymous"


def _rate_limit_error_content(request: Request, *, retry_after_seconds: int, limit: int) -> dict[str, Any]:
    message = f"Request rate limit reached. Retry in {retry_after_seconds} seconds."
    return jsonable_encoder(
        {
            "detail": message,
            "code": "request_rate_limit_exceeded",
            "message": message,
            "request_id": request.headers.get("X-Request-ID") or "unknown",
            "retry_after_seconds": retry_after_seconds,
            "error": "request_rate_limit_exceeded",
            "error_source": "agentflow",
            "error_category": "request_rate_limit",
            "retryable": True,
            "limit_per_minute": limit,
        }
    )


class HeavyRouteRateLimitMiddleware:
    """Apply a Redis-backed fixed-window rate limit to heavy POST routes."""

    def __init__(self, app: ASGIApp, *, limit_per_minute: int = HEAVY_ROUTE_RATE_LIMIT_RPM) -> None:
        self.app = app
        self.limit_per_minute = limit_per_minute

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        template = _route_template(str(scope.get("method", "")).upper(), str(scope.get("path", "")))
        if template is None or self.limit_per_minute <= 0:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        identity = _key_segment(await _bucket_identity(request))
        route = _key_segment(template)

        redis = await get_shared_redis()
        if redis is None:
            safe_increment(
                "request_rate_limit.fail_open",
                tags=[f"route:{route}", f"identity:{identity}", "reason:redis_unavailable"],
            )
            await self.app(scope, receive, send)
            return

        now = int(time.time())
        window = now // _WINDOW_SECONDS
        retry_after_seconds = max(((window + 1) * _WINDOW_SECONDS) - now, 1)
        key = f"agentflow:ratelimit:{identity}:{route}:{window}"

        try:
            count = int(await redis.incr(key))
            if count == 1:
                await redis.expire(key, _WINDOW_SECONDS + 5)
        except Exception as exc:  # noqa: BLE001 - Redis is optional for request throttling
            logger.warning(f"Heavy-route rate-limit Redis check failed, allowing request: {exc}")
            safe_increment(
                "request_rate_limit.fail_open",
                tags=[f"route:{route}", f"identity:{identity}", "reason:redis_error"],
            )
            await self.app(scope, receive, send)
            return

        if count <= self.limit_per_minute:
            await self.app(scope, receive, send)
            return

        response = JSONResponse(
            status_code=429,
            content=_rate_limit_error_content(
                request,
                retry_after_seconds=retry_after_seconds,
                limit=self.limit_per_minute,
            ),
            headers={"Retry-After": str(retry_after_seconds)},
        )
        await response(scope, receive, send)


__all__ = ["HeavyRouteRateLimitMiddleware"]
