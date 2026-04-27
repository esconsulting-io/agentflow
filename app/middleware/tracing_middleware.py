"""Starlette middleware for request tracing and request_id propagation."""

from __future__ import annotations

import json
from typing import Any
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from framework.logging.enhanced_logger import request_id_var
from framework.observability.tracing import get_current_span


class TracingMiddleware(BaseHTTPMiddleware):
    """Populates ``request_id_var``, tags the active DD span, and extracts
    ``conversation_id`` from chat endpoint POST bodies on a best-effort basis.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        # 1. Generate or read request_id
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        token = request_id_var.set(request_id)

        try:
            # 2. Tag the active ddtrace span (if present)
            span = get_current_span()
            if span is not None:
                span.set_tag("request_id", request_id)

                # Read tenant from DB context
                try:
                    from framework.database.connection import get_current_tenant

                    tenant = get_current_tenant()
                    if tenant:
                        span.set_tag("tenant", tenant)
                except (ConnectionError, TimeoutError, ValueError):
                    pass

            # 3. Best-effort conversation_id extraction for agent chat POSTs
            if request.method == "POST" and _is_chat_endpoint(request.url.path):
                conversation_id = await _extract_conversation_id(request)
                if conversation_id and span is not None:
                    span.set_tag("conversation_id", conversation_id)

            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            request_id_var.reset(token)


def _is_chat_endpoint(path: str) -> bool:
    """Return True for paths that likely carry a conversation payload."""
    chat_segments = ("/execute", "/chat", "/completions")
    return any(seg in path for seg in chat_segments)


async def _extract_conversation_id(request: Request) -> str | None:
    """Try to read ``conversation_id`` from a JSON body without consuming it.

    Returns None on any failure — this is strictly best-effort.
    """
    try:
        body = await request.body()
        if body:
            data: Any = json.loads(body)
            if isinstance(data, dict):
                return data.get("conversation_id")
    except (json.JSONDecodeError, KeyError, TypeError):
        pass
    return None
