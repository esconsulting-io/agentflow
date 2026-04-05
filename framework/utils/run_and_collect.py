"""
Non-stream execution helpers.

These utilities are intended for scripts, tests, and local usage where callers want to
run an executable and collect a final value + the full event trace (like Strands'
AgentResult-style return), without changing the server/SSE contract.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from framework.models.executable import Event, EventType, Executable
from framework.utils.event_collection import collect_events_to_json
from framework.utils.sse import safe_json_serialize


@dataclass(frozen=True)
class RunResult:
    """
    Result of running an Executable in non-streaming mode.

    - `final`: the raw `result` from the root END event (may be any JSONable object)
    - `final_text`: a best-effort string rendering of `final` (useful for agents)
    - `events`: list of normalized event dicts (same shape as API non-stream responses)
    - `metrics`: dict of END-event metrics fields (if present)
    """

    final: Any | None
    final_text: str
    events: list[dict[str, Any]]
    metrics: dict[str, Any] | None

    def __str__(self) -> str:  # pragma: no cover
        return self.final_text

    def to_dict(self) -> dict[str, Any]:
        return {
            "final": safe_json_serialize(self.final),
            "final_text": self.final_text,
            "events": self.events,
            "metrics": self.metrics,
        }


def _final_to_text(final: Any | None) -> str:
    if final is None:
        return ""
    if isinstance(final, str):
        return final
    try:
        return json.dumps(safe_json_serialize(final), ensure_ascii=False)
    except (json.JSONDecodeError, KeyError, TypeError):
        return str(final)


async def run_and_collect(
    executable: Executable,
    *,
    input: str,
    **run_kwargs: Any,
) -> RunResult:
    """
    Run an executable and collect (final_text, events, metrics).

    This is intentionally small and opinionated:
    - Uses `Executable.run(...)` (so cancellation/metrics behavior is unchanged)
    - Collects events in the same JSON shape as the HTTP non-stream endpoints
    """
    final: Any | None = None
    metrics: dict[str, Any] | None = None

    async def _iter_events() -> AsyncIterator[Event]:
        async for ev in executable.run(input=input, **run_kwargs):
            yield ev

    # Collect raw events (JSON-shaped)
    events = await collect_events_to_json(_iter_events())

    # Best-effort: derive final + metrics from the last END event
    for ev in reversed(events):
        if ev.get("type") == EventType.END.value and isinstance(ev.get("content"), dict):
            content = ev["content"]
            final = content.get("result")
            # Everything except "result" is treated as metrics payload
            metrics = {k: v for k, v in content.items() if k != "result"} or None
            break

    return RunResult(
        final=final,
        final_text=_final_to_text(final),
        events=events,
        metrics=metrics,
    )
