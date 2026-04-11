"""
Event collection utilities.

These helpers centralize the logic for collecting a streamed `Event` sequence into a
JSON-ready list (used by both HTTP non-stream responses and local utilities).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.models.executable import Event
from framework.utils.sse import event_to_base_dict, safe_json_serialize

logger = get_logger()


async def collect_events_to_json(event_generator: AsyncIterator[Any]) -> list[dict[str, Any]]:
    """
    Collect all events from a generator and return JSON-ready dicts.

    Contract:
    - For `Event` objects: `Event.seq` MUST be present (not None). If missing, that's a bug.
    - For non-`Event` objects: preserve existing behavior by including a monotonically
      increasing `seq` for deterministic ordering in the returned list.
    """
    events: list[dict[str, Any]] = []
    seq_fallback = 0
    try:
        async for event in event_generator:
            if isinstance(event, Event):
                # Filter internal orchestration marker events from outbound responses.
                # These are delta events carrying {final_response, tool_calls}; they are
                # consumed by _process_chat_turn and should never reach clients. The
                # same filter lives in sse.py so both streaming and non-streaming
                # endpoints behave identically.
                if (
                    event.type.value == "delta"
                    and isinstance(event.content, dict)
                    and "final_response" in event.content
                    and "tool_calls" in event.content
                ):
                    continue

                if event.seq is None:
                    raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

                events.append(event_to_base_dict(event))
            else:
                # Non-Event objects are supported for specialized streams.
                events.append({"content": safe_json_serialize(event), "seq": seq_fallback})
                seq_fallback += 1
    except (KeyError, TypeError, ValueError) as e:
        logger.error(f"Error collecting events: {e}")
        events.append(
            {
                "type": "error",
                "content": {"error_message": str(e), "error_type": type(e).__name__},
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "seq": seq_fallback,
            }
        )
    return events
