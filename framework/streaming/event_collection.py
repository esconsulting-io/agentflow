"""
Event collection utilities.

These helpers centralize the logic for collecting a streamed `Event` sequence into a
JSON-ready list (used by both HTTP non-stream responses and local utilities).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event, EventType, is_reasoning_content_type
from framework.services.artifact_draft_projection import LiveDraftWithholder
from framework.streaming.event_json import event_to_public_dict, is_trace_phase_event
from framework.utils.serialization import safe_json_serialize

logger = get_logger()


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


async def collect_events_to_json(
    event_generator: AsyncIterator[Any],
    *,
    include_trace_phases: bool = False,
) -> list[dict[str, Any]]:
    """
    Collect all events from a generator and return JSON-ready dicts.

    Contract:
    - For `Event` objects: `Event.seq` MUST be present (not None). If missing, that's a bug.
    - For non-`Event` objects: preserve existing behavior by including a monotonically
      increasing `seq` for deterministic ordering in the returned list.
    - Collection failures are logged and re-raised.
    - Trace-phase diagnostics are hidden unless `include_trace_phases` is true.
    """
    events: list[dict[str, Any]] = []
    seq_fallback = 0
    draft_withholder = LiveDraftWithholder()
    try:
        async for event in event_generator:
            if isinstance(event, Event):
                if event.seq is None:
                    raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")
                if not include_trace_phases and is_trace_phase_event(event):
                    continue

                events.append(await draft_withholder.project(event_to_public_dict(event)))
            else:
                # Non-Event objects are supported for specialized streams.
                events.append({"content": safe_json_serialize(event), "seq": seq_fallback})
                seq_fallback += 1
    except (KeyError, TypeError, ValueError) as e:
        logger.error(f"Error collecting events: {e}", event="stream.event_collection_failed")
        raise
    return events
