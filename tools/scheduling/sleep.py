"""
Sleep scheduling tool.

Persists scheduled pauses in the tenant database.
A background worker delivers the follow-up prompt after the time elapses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.scheduling.store import create_scheduled_wakeup
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()

_MIN_SLEEP_SECONDS = 1
_MAX_SLEEP_SECONDS = 86_400
_DEFAULT_MAX_ATTEMPTS = 5


def _validate_sleep_seconds(seconds: int) -> None:
    if seconds < _MIN_SLEEP_SECONDS or seconds > _MAX_SLEEP_SECONDS:
        raise ToolError(
            f"seconds must be between {_MIN_SLEEP_SECONDS} and {_MAX_SLEEP_SECONDS}",
            tool_name="sleep",
            details={"seconds": seconds},
        )


@tool(
    name="sleep",
    label="Sleep",
    description=(
        "Schedule a pause for the specified number of seconds. "
        "Use when you need to wait for a reply, a process, or a future time to act. "
        "You are stateless between turns - you have no memory beyond the conversation "
        "history. You may leave a note for yourself; after the time elapses it will "
        "appear in the conversation as a prompt for your next turn. "
        "After calling sleep, send your final message to the user. "
        "Do not call additional tools after sleep."
    ),
    tags=["scheduling", "sleep", "wait"],
    group="Scheduling",
    icon="moon",
    icon_type="heroicon",
)
async def sleep(seconds: int, note: str = "", **kwargs: Any) -> dict[str, Any]:
    """
    Schedule a pause on the current conversation.

    Args:
        seconds: Number of seconds to pause (1 to 86400).
        note: Optional note to yourself for when the pause ends.

    Returns:
        Dict confirming the pause has been scheduled.
    """
    _validate_sleep_seconds(seconds)
    note = " ".join(note.split())

    conversation_id = kwargs.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise ToolError(
            "sleep requires conversation_id",
            tool_name="sleep",
            details={"conversation_id": conversation_id},
        )
    conversation_id = conversation_id.strip()

    tool_call_id = kwargs.get("call_id")
    if not isinstance(tool_call_id, str) or not tool_call_id.strip():
        raise ToolError(
            "sleep requires call_id",
            tool_name="sleep",
            details={"call_id": tool_call_id},
        )
    tool_call_id = tool_call_id.strip()

    task_id = build_call_id("sleep")
    scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    await create_scheduled_wakeup(
        wakeup_id=task_id,
        conversation_id=conversation_id,
        tool_call_id=tool_call_id,
        note=note,
        scheduled_seconds=seconds,
        run_at=scheduled_for,
        max_attempts=_DEFAULT_MAX_ATTEMPTS,
    )

    logger.info(
        "Scheduled sleep",
        extra={
            "task_id": task_id,
            "conversation_id": conversation_id,
            "tool_call_id": tool_call_id,
            "seconds": seconds,
            "scheduled_for": scheduled_for.isoformat(),
            "note": note,
        },
    )

    return {
        "status": "scheduled",
        "seconds": seconds,
        "note": note,
        "task_id": task_id,
    }
