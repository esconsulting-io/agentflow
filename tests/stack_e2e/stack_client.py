"""Chat helpers shared by the stack E2E tests."""

from __future__ import annotations

import json
import uuid

import httpx

# Code-defined MainAgent (agents/main_agent.py); synced into every tenant.
MAIN_AGENT_ID = "314c9222-262c-4110-822f-f81e34b7859f"


def echo_token() -> str:
    return uuid.uuid4().hex[:16]


def chat(
    api: httpx.Client,
    agent_id: str,
    message: str,
    *,
    stream: bool = True,
    conversation_id: str | None = None,
) -> tuple[str, list[dict]]:
    """Send one turn and return (conversation id, events) after asserting no error event."""
    body = {
        "message": message,
        "message_id": f"up_{uuid.uuid4().hex}",
        "stream": stream,
        "selected_tools": [],
        "conversation_id": conversation_id,
    }
    response = api.post(f"/agents/{agent_id}/chat", json=body)
    assert response.status_code == 200, response.text
    if stream:
        assert response.headers["content-type"].startswith("text/event-stream")
        events = [
            json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")
        ]
        accepted = [event for event in events if event["type"] == "stream_accepted"]
        assert accepted, events[:5]
        conversation_id = accepted[0]["content"]["conversation_id"]
    else:
        payload = response.json()
        events = payload["events"]
        conversation_id = payload["conversation_id"]
    assert not [event for event in events if event["type"] == "error"], events
    assert conversation_id
    return conversation_id, events


def root_text(events: list[dict]) -> tuple[str, str]:
    """(joined root text deltas, root end result) of a chat turn."""
    deltas = "".join(
        event["content"]
        for event in events
        if event["type"] == "delta"
        and not event.get("parent_call_id")
        and isinstance(event.get("content"), str)
        and (event.get("metadata") or {}).get("content_type") != "reasoning"
    )
    ends = [event for event in events if event["type"] == "end" and not event.get("parent_call_id")]
    assert len(ends) == 1, [event["type"] for event in events]
    return deltas, ends[0]["content"]["result"]
