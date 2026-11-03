"""
Event collection utilities.

These helpers centralize the logic for collecting a streamed `Event` sequence into a
JSON-ready list (used by both HTTP non-stream responses and local utilities).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventType, is_reasoning_content_type
from framework.services.artifact_draft_projection import LiveDraftWithholder
from framework.utils.sse import event_to_public_dict, is_trace_phase_public_event, safe_json_serialize

logger = get_logger()

CollectionErrorPolicy = Literal["raise", "capture"]


def visible_text_delta(event: Any) -> str | None:
    """Return user-visible streamed text, excluding reasoning and non-text deltas."""
    if not isinstance(event, Event) or event.type != EventType.DELTA or not isinstance(event.content, str):
        return None
    content_type = getattr(event.metadata, "content_type", None)
    if is_reasoning_content_type(content_type):
        return None
    return event.content


def get_end_event_result(event: Any) -> tuple[bool, Any]:
    """Return ``(True, result)`` for END events that carry the executable result payload."""
    if (
        isinstance(event, Event)
        and event.type == EventType.END
        and isinstance(event.content, dict)
        and "result" in event.content
    ):
        return True, event.content["result"]
    return False, None


async def _drain_event_generator(event_generator: AsyncIterator[Any]) -> None:
    # Exhaust the remaining items so the generator's ``finally`` (metrics
    # flush, span close) runs. The loop binds each item to ``_`` without
    # unpacking, so it is shape-agnostic — it never decomposes a tuple and
    # cannot raise ``TypeError`` regardless of item type. This only ever
    # drains the public agent stream, which yields plain ``Event``s; the
    # internal ``(Event | None, ChatTurnPayload | None)`` tuple protocol of
    # ``Agent.chat()``/``_process_chat_turn`` is consumed inside ``agent.py``
    # and never escapes to ``collect_events_to_json``.
    async for _ in event_generator:
        pass


async def collect_events_to_json(
    event_generator: AsyncIterator[Any],
    *,
    collection_error_policy: CollectionErrorPolicy = "raise",
    include_trace_phases: bool = False,
) -> list[dict[str, Any]]:
    """
    Collect all events from a generator and return JSON-ready dicts.

    Contract:
    - For `Event` objects: `Event.seq` MUST be present (not None). If missing, that's a bug.
    - For non-`Event` objects: preserve existing behavior by including a monotonically
      increasing `seq` for deterministic ordering in the returned list.
    - `collection_error_policy` defaults to `"raise"` so production callers fail closed.
      Use `"capture"` only for legacy/local utilities that intentionally want collection
      failures returned as error events.
    - Trace-phase diagnostics are hidden unless `include_trace_phases` is true.
    """
    if collection_error_policy not in ("raise", "capture"):
        raise ValueError("collection_error_policy must be 'raise' or 'capture'")

    events: list[dict[str, Any]] = []
    seq_fallback = 0
    draft_withholder = LiveDraftWithholder()
    try:
        async for event in event_generator:
            if isinstance(event, Event):
                if event.seq is None:
                    raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")
                if not include_trace_phases and is_trace_phase_public_event(event):
                    continue

                events.append(await draft_withholder.project(event_to_public_dict(event)))
            else:
                # Non-Event objects are supported for specialized streams.
                events.append({"content": safe_json_serialize(event), "seq": seq_fallback})
                seq_fallback += 1
    except (KeyError, TypeError, ValueError) as e:
        logger.error(f"Error collecting events: {e}")
        if collection_error_policy == "capture":
            events.append(
                {
                    "type": "error",
                    "content": {
                        "error_message": str(e),
                        "error_type": type(e).__name__,
                    },
                    "seq": seq_fallback,
                }
            )
            await _drain_event_generator(event_generator)
            return events
        raise
    return events
