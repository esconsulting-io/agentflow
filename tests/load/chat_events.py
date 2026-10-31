"""Decide how a streamed chat turn ended.

An ``end`` event alone does not mean success: a cancelled turn emits one too,
and with ``verbose`` so does every nested call. A turn completed only when the
root call's ``end`` reports success and, when the stand-in provider's reply is
known, carries exactly that reply.

``chat.js`` implements the same rule for the k6 phase.
"""

import json
from typing import Any

COMPLETED = "completed"
CANCELLED = "cancelled"
FAILED = "failed"
WRONG_ANSWER = "wrong_answer"
# The stream closed without a terminal event for the root call.
INCOMPLETE = "incomplete"


def parse_events(body: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {")]


def turn_outcome(events: list[dict[str, Any]], expected_answer: str | None) -> str:
    root = [event for event in events if event.get("call_id") and event.get("call_id") == event.get("root_call_id")]
    if any(event["type"] == "run_cancelled" for event in root):
        return CANCELLED
    if any(event["type"] == "error" for event in root):
        return FAILED
    end = next((event for event in root if event["type"] == "end"), None)
    if end is None:
        return INCOMPLETE
    metadata = end.get("metadata") or {}
    content = end.get("content") or {}
    result = content.get("result")
    if metadata.get("execution_status") == "cancelled" or (isinstance(result, dict) and result.get("cancelled")):
        return CANCELLED
    if metadata.get("terminal_outcome") is not None or content.get("success") is not True:
        return FAILED
    if not isinstance(result, str) or not result.strip():
        return FAILED
    if expected_answer is not None and result.strip() != expected_answer.strip():
        return WRONG_ANSWER
    return COMPLETED
