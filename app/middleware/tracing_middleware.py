"""Pure-ASGI middleware that correlates each request with a request id.

``RequestSizeLimitMiddleware`` runs outside this middleware and owns
creating/setting ``request_id_var`` (so a 413 from the size guard carries
the same id the trace uses). This middleware adopts that value, tags the
active Datadog span with it, and injects the ``X-Request-ID`` response
header. ``conversation_id`` span-tagging lives in the chat/execute route
handlers, which already hold the validated request model — keeping this
middleware off the per-keystroke request-body path.
"""

from __future__ import annotations

import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.middleware.request_size_limit import request_id_from_headers
from framework.database.connection import get_current_tenant
from framework.logging.enhanced_logger import request_id_var
from framework.observability.tracing import get_current_span


class TracingMiddleware:
    """ASGI middleware that propagates ``request_id`` and tags the DD span."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # RequestSizeLimitMiddleware (outermost) already set request_id_var;
        # adopt it. The header/uuid fallbacks only matter if this middleware
        # is mounted without that guard (e.g. isolated tests).
        request_id = request_id_var.get(None) or request_id_from_headers(scope) or str(uuid.uuid4())
        token = request_id_var.set(request_id)

        try:
            span = get_current_span()
            if span is not None:
                span.set_tag("request_id", request_id)
                tenant = get_current_tenant()
                if tenant:
                    span.set_tag("tenant", tenant)

            async def send_wrapper(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    headers.append((b"x-request-id", request_id.encode("latin-1", errors="ignore")))
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, receive, send_wrapper)
        finally:
            request_id_var.reset(token)
