"""Fixed-window request limiter for explicitly expensive API routes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import hashlib
import time
from typing import Any

from fastapi.routing import APIRoute
from pydantic import JsonValue
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute
from starlette.types import ASGIApp, Receive, Scope, Send

from agentflow_core.app.api_errors import api_error_content, error_request_id
from agentflow_core.app.middleware.auth.dependencies import cached_rate_limit_subject, verified_tenant_from_token
from agentflow_core.config.settings import (
    HEAVY_ROUTE_PRINCIPAL_RPM,
    HEAVY_ROUTE_RATE_LIMIT_RPM,
    production_like_environment,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.utils.rate_limit import exceeded_request_limit, increment_window_counter
from agentflow_core.utils.redis_pool import get_shared_redis

logger = get_logger()

_WINDOW_SECONDS = 60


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
    details: dict[str, JsonValue] = {
        "request_id": error_request_id(request),
        "retry_after_seconds": retry_after_seconds,
        "error_source": "agentflow",
        "error_category": "request_rate_limit",
        "retryable": True,
        "limit_per_minute": limit,
    }
    # Existing SDKs also read the retry metadata from the top level.
    return api_error_content(
        code=ErrorCode.REQUEST_RATE_LIMIT_EXCEEDED,
        message=message,
        details=details,
        request_id=error_request_id(request),
        retryable=True,
        retry_after_seconds=retry_after_seconds,
        detail=message,
        legacy_fields={
            "error": ErrorCode.REQUEST_RATE_LIMIT_EXCEEDED,
            "error_source": "agentflow",
            "error_category": "request_rate_limit",
            "limit_per_minute": limit,
        },
    )


class HeavyRouteRateLimitMiddleware:
    """Apply a Redis-backed fixed-window rate limit to heavy POST routes."""

    def __init__(
        self, app: ASGIApp, *, routes: Sequence[BaseRoute], limit_per_minute: int = HEAVY_ROUTE_RATE_LIMIT_RPM
    ) -> None:
        self.routes = tuple(
            route
            for route in routes
            if isinstance(route, APIRoute) and (route.openapi_extra or {}).get("x-agentflow-heavy-route") is True
        )
        self.app = app
        self.principal_limit = min(HEAVY_ROUTE_PRINCIPAL_RPM, limit_per_minute)
        self.limit_per_minute = limit_per_minute

    async def _unavailable(self, scope: Scope, receive: Receive, send: Send) -> None:
        safe_increment("request_rate_limit.unavailable")
        response = JSONResponse(
            status_code=503,
            content=api_error_content(
                code=ErrorCode.REQUEST_RATE_LIMIT_UNAVAILABLE,
                message="Request rate-limit coordination is temporarily unavailable.",
                details={"retryable": True, "retry_after_seconds": 1},
                request_id=error_request_id(Request(scope, receive)),
                retryable=True,
                retry_after_seconds=1,
            ),
            headers={"Retry-After": "1", "X-Request-ID": error_request_id(Request(scope, receive))},
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        template = next(
            (
                route.path
                for route in self.routes
                if scope["method"] in route.methods and route.path_regex.fullmatch(scope["path"])
            ),
            None,
        )
        if template is None or self.limit_per_minute <= 0:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        identity = await _bucket_identity(request)
        route = _key_segment(template)

        redis = await get_shared_redis()
        if redis is None:
            if production_like_environment():
                await self._unavailable(scope, receive, send)
                return
            safe_increment(
                "request_rate_limit.fail_open",
                tags=[f"route:{route}", f"identity:{identity}", "reason:redis_unavailable"],
            )
            await self.app(scope, receive, send)
            return

        now = int(time.time())
        window = now // _WINDOW_SECONDS
        retry_after_seconds = max(((window + 1) * _WINDOW_SECONDS) - now, 1)
        bucket = hashlib.sha256(identity.encode()).hexdigest()
        # Both quota keys share a Redis Cluster slot.
        key = f"agentflow:ratelimit:{{{bucket}}}:{route}:{window}"
        token = _bearer_token(request)
        subject = cached_rate_limit_subject(request, token) if token and identity.startswith("tenant:") else None
        ttl = _WINDOW_SECONDS + 5

        try:
            async with asyncio.timeout(1):
                if subject:
                    digest = hashlib.sha256(subject.encode()).hexdigest()
                    limit = await exceeded_request_limit(
                        redis,
                        key,
                        f"{key}:principal:{digest}",
                        tenant_limit=self.limit_per_minute,
                        principal_limit=self.principal_limit,
                        ttl_seconds=ttl,
                    )
                else:
                    count = await increment_window_counter(redis, key, ttl_seconds=ttl)
                    limit = self.limit_per_minute if count > self.limit_per_minute else 0
        except Exception as exc:  # noqa: BLE001 - local environments may proceed without shared throttling
            logger.warning(
                "Heavy-route rate-limit Redis check failed",
                event="request_rate_limit.redis_error",
                data={"error_type": type(exc).__name__},
                exc_info=True,
            )
            if production_like_environment():
                await self._unavailable(scope, receive, send)
                return
            safe_increment(
                "request_rate_limit.fail_open",
                tags=[f"route:{route}", f"identity:{identity}", "reason:redis_error"],
            )
            await self.app(scope, receive, send)
            return

        if limit == 0:
            await self.app(scope, receive, send)
            return

        response = JSONResponse(
            status_code=429,
            content=_rate_limit_error_content(
                request,
                retry_after_seconds=retry_after_seconds,
                limit=limit,
            ),
            headers={"Retry-After": str(retry_after_seconds), "X-Request-ID": error_request_id(request)},
        )
        await response(scope, receive, send)


__all__ = ["HeavyRouteRateLimitMiddleware"]
