"""Shared no-op span used by tracing and LLM observability when backends are unavailable."""

from __future__ import annotations

from typing import Any


class NoOpSpan:
    """Minimal stand-in for a Datadog span.

    Must expose the same attributes that ddtrace LLMObs accesses on real spans
    (e.g. ``span_type``, ``finished``, ``resource``) so that best-effort
    observability code never raises ``AttributeError``.
    """

    trace_id: int = 0
    span_id: int = 0
    span_type: str | None = None
    resource: str | None = None
    finished: bool = False

    def set_tag(self, key: str, value: Any) -> None:  # noqa: ARG002
        pass

    def set_tags(self, tags: dict[str, Any]) -> None:  # noqa: ARG002
        pass

    def set_metric(self, key: str, value: float) -> None:  # noqa: ARG002
        pass

    def finish(self) -> None:
        pass

    def set_exc_info(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:  # noqa: ARG002
        pass


NOOP_SPAN = NoOpSpan()
