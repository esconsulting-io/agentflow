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

import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentflow_core.app.middleware.request_size_limit import request_id_from_headers
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.lease_accounting import request_lease_accounting
from agentflow_core.logging.enhanced_logger import request_id_var
from agentflow_core.observability.tracing import get_current_span

REQUEST_RECEIVED_AT_SCOPE_KEY = "agentflow.request_received_at"


class TracingMiddleware:
    """ASGI middleware that propagates ``request_id`` and tags the DD span."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Stamp before FastAPI reads the body or resolves dependencies. Route
        # handlers use this for user-perceived TTFT; a handler-local stamp
        # would silently omit JSON parsing and authentication latency.
        scope[REQUEST_RECEIVED_AT_SCOPE_KEY] = time.perf_counter()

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
                    headers = [
                        (name, value) for name, value in message.get("headers", []) if name.lower() != b"x-request-id"
                    ]
                    headers.append((b"x-request-id", request_id.encode("latin-1", errors="ignore")))
                    message = {**message, "headers": headers}
                await send(message)

            # CONN-1: record the most tenant sessions this request held at once.
            with request_lease_accounting():
                await self.app(scope, receive, send_wrapper)
        finally:
            request_id_var.reset(token)
