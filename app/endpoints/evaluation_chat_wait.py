"""Waiting for an automated evaluation chat to reach its terminal response."""

import asyncio
import contextlib
from typing import Any

from app.endpoints.chat_replay import existing_chat_response_payload
from framework.conversation_management.conversation_service import ConversationService, is_stale_conversation_run
from framework.database.base import CONVERSATION_RUN_TERMINAL_STATUSES
from framework.database.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from framework.utils.json_types import JsonObject

# The longest an evaluation waits for a chat's next commit before it reads the chat's run again.
_EVALUATION_CHAT_RECHECK_SECONDS = 5


async def await_evaluation_chat_response(response: Any) -> JsonObject:
    """Wait for the terminal payload returned by automated ordinary chat."""
    if not isinstance(response, dict):
        raise RuntimeError("Evaluation chat response was not an object")
    if not response.get("in_progress"):
        return response

    conversation_id = response.get("conversation_id")
    message_id = response.get("message_id")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise RuntimeError("Evaluation chat response is missing conversation_id")
    if not isinstance(message_id, str) or not message_id:
        raise RuntimeError("Evaluation chat response is missing message_id")

    while True:
        wake_cursor = await capture_conversation_stream_wake_cursor(conversation_id)
        # Every commit to the conversation wakes this loop, so it reads one run row until that run has ended.
        runs = await ConversationService.list_runs(conversation_id, message_id=message_id, limit=1)
        if not runs or runs[0].status in CONVERSATION_RUN_TERMINAL_STATUSES or is_stale_conversation_run(runs[0]):
            terminal_response = await existing_chat_response_payload(conversation_id, message_id)
            if terminal_response is None:
                raise RuntimeError("Evaluation chat response disappeared before completion")
            if isinstance(terminal_response, dict) and not terminal_response.get("in_progress"):
                return terminal_response
        with contextlib.suppress(asyncio.TimeoutError):
            await wait_for_conversation_stream_change(wake_cursor, timeout_seconds=_EVALUATION_CHAT_RECHECK_SECONDS)
