"""Request-scoped debug-capture flag for detailed telemetry.

Detailed per-turn telemetry — phase-trace rows and the durable
``llm_request_snapshots`` (full as-sent system prompt + tool schema + params) —
is opt-in, not always-on. A turn captures it only when the originating request
asked for it (``debug=true``).

The phase-trace decision is made in the request handlers, which hold both the
request and the resolved conversation. The snapshot recorder, however, lives at
the LiteLLM choke point deep in the stack and never sees the request object, so
the effective signal is propagated request-scoped via this ContextVar exactly
the way ``framework.observability.usage_context`` propagates principal
attribution: the handler ``set``s it once the effective flag is known, and the
recorder ``get``s it at the capture gate.

``asyncio`` copies the context at task-creation time, so the detached streaming
task and every sub-agent LLM call spawned after the handler sets the flag
inherit it. Off-turn/background work (scheduled jobs, guardrails) that runs
outside a request never sets it, so it defaults ``False`` and captures nothing.
"""

from __future__ import annotations

from contextvars import ContextVar

DEBUG_CAPTURE_METRIC_KEY = "debug_capture"

# Set by the chat / direct-run handlers once the effective capture signal
# (``request.debug``) is known; read by
# ``record_llm_request_snapshot`` at the capture gate.
request_debug_capture: ContextVar[bool] = ContextVar("request_debug_capture", default=False)


__all__ = ["DEBUG_CAPTURE_METRIC_KEY", "request_debug_capture"]
