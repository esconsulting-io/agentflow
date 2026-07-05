"""
Sleep scheduling tool.

Persists scheduled pauses in the tenant database.
A background worker delivers the follow-up prompt after the time elapses.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import Field

from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GOAL_ACTIVE_STATUSES
from framework.logging.enhanced_logger import get_logger
from framework.scheduling.store import create_scheduled_wakeup
from framework.services.goal_service import GoalService
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()

_MIN_SLEEP_SECONDS = 1
_MAX_SLEEP_SECONDS = 86_400
_MAX_SLEEP_NOTE_CHARS = 2_000
_DEFAULT_MAX_ATTEMPTS = 5

SleepSeconds = Annotated[
    int,
    Field(
        ge=_MIN_SLEEP_SECONDS,
        le=_MAX_SLEEP_SECONDS,
        description="Seconds until the wake-up fires. Must be between 1 second and 24 hours.",
    ),
]
SleepNote = Annotated[
    str,
    Field(
        max_length=_MAX_SLEEP_NOTE_CHARS,
        description="Optional note to show the agent when the wake-up fires.",
    ),
]


def _validate_sleep_seconds(seconds: int) -> None:
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        raise ToolError(
            "seconds must be an integer",
            tool_name="sleep",
        )
    if seconds < _MIN_SLEEP_SECONDS or seconds > _MAX_SLEEP_SECONDS:
        raise ToolError(
            f"seconds must be between {_MIN_SLEEP_SECONDS} and {_MAX_SLEEP_SECONDS}",
            tool_name="sleep",
        )


def _require_runtime_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise ToolError(
            f"sleep requires {field_name}",
            tool_name="sleep",
        )
    return value


@tool(
    name="sleep",
    agent=["MainAgent"],
    label="Sleep",
    description=(
        "Schedule a wake-up in the current conversation for 1 second to 24 hours from now. "
        "Use only for short same-conversation pauses outside active goals, such as waiting 10 minutes or resuming "
        "in an hour. For active goals, use delay, wait_until, or wait_for_any instead. "
        "If an active goal is waiting, use delay/wait_until instead - sleep pauses only this conversation, "
        "not the goal. "
        "Use tasks for user-owned reminders and create_automation for recurring work, event listeners, "
        "or future customer follow-ups that should run automatically. "
        "You may include a note that will be shown to the agent when the wake-up fires. "
        "After calling sleep, send your final message to the user and do not call additional tools."
    ),
    tags=["scheduling", "sleep", "wait"],
    group="Scheduling",
    icon="clock",
    icon_type="heroicon",
    require_approval=True,
    progress_updates=(("scheduling_wakeup", "Scheduling the wake-up..."),),
)
async def sleep(seconds: SleepSeconds, note: SleepNote = "", **kwargs: Any) -> dict[str, Any]:
    """
    Schedule a pause on the current conversation.

    If an active goal is waiting, use delay/wait_until instead - sleep pauses only this conversation, not the goal.

    Args:
        seconds: Number of seconds to pause (1 to 86400).
        note: Optional note to yourself for when the pause ends.

    Returns:
        Dict confirming the pause has been scheduled.
    """
    _validate_sleep_seconds(seconds)
    if not isinstance(note, str):
        raise ToolError("note must be a string", tool_name="sleep")
    if len(note) > _MAX_SLEEP_NOTE_CHARS:
        raise ToolError(f"note cannot exceed {_MAX_SLEEP_NOTE_CHARS} characters", tool_name="sleep")

    conversation_id = _require_runtime_id(kwargs.get("conversation_id"), "conversation_id")
    tool_call_id = _require_runtime_id(kwargs.get("call_id"), "call_id")
    request_context = kwargs.get("request_context")
    if isinstance(request_context, RuntimeContext) and request_context.goal_mode_active:
        _raise_goal_sleep_error()
    try:
        active_goal = await GoalService.get_active_goal(conversation_id)
    except Exception as exc:  # noqa: BLE001 - fail closed so goal-mode waits cannot fall back to legacy sleep.
        raise ToolError(
            "sleep could not verify whether this conversation has an active goal. "
            "Use delay, wait_until, or wait_for_any for goal waits.",
            tool_name="sleep",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        ) from exc
    if active_goal is not None and active_goal.goal.status in GOAL_ACTIVE_STATUSES:
        _raise_goal_sleep_error()

    wakeup_id = build_call_id("sleep")
    scheduled_for = datetime.now(timezone.utc) + timedelta(seconds=seconds)
    await create_scheduled_wakeup(
        wakeup_id=wakeup_id,
        conversation_id=conversation_id,
        tool_call_id=tool_call_id,
        note=note,
        scheduled_seconds=seconds,
        run_at=scheduled_for,
        max_attempts=_DEFAULT_MAX_ATTEMPTS,
    )

    logger.info(
        "Scheduled sleep",
        data={
            "wakeup_id": wakeup_id,
            "conversation_id": conversation_id,
            "tool_call_id": tool_call_id,
            "seconds": seconds,
            "scheduled_for": scheduled_for.isoformat(),
        },
    )

    return {
        "status": "scheduled",
        "seconds": seconds,
        "scheduled_for": scheduled_for.isoformat(),
        "note": note,
        "wakeup_id": wakeup_id,
    }


def _raise_goal_sleep_error() -> None:
    raise ToolError(
        "sleep is for simple non-goal pauses. Active goals must use delay, wait_until, or wait_for_any.",
        tool_name="sleep",
        is_retryable=False,
        error_type="VALIDATION_ERROR",
    )
