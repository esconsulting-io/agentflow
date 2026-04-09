"""
In-memory call state store for tracking live Vapi call status.

Webhook events from Vapi upsert state here; the frontend polls it via
GET /api/calls/{vapi_call_id}.
"""

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

_store: dict[str, "VapiCallState"] = {}
_lock = asyncio.Lock()


@dataclass
class VapiCallState:
    vapi_call_id: str
    status: str  # queued, ringing, in-progress, ended, error
    phone_number: str
    contact_name: str | None
    objective: str
    transcript_messages: list[dict[str, Any]] = field(default_factory=list)
    partial_transcript: str | None = None
    summary: str | None = None
    recording_url: str | None = None
    ended_reason: str | None = None
    duration_seconds: int | None = None
    cost: float | None = None
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)

    def to_dict(self) -> dict[str, Any]:
        return {
            "vapi_call_id": self.vapi_call_id,
            "status": self.status,
            "phone_number": self.phone_number,
            "contact_name": self.contact_name,
            "objective": self.objective,
            "transcript_messages": self.transcript_messages,
            "partial_transcript": self.partial_transcript,
            "summary": self.summary,
            "recording_url": self.recording_url,
            "ended_reason": self.ended_reason,
            "duration_seconds": self.duration_seconds,
            "cost": self.cost,
        }


async def register_call(
    vapi_call_id: str,
    *,
    phone_number: str,
    contact_name: str | None,
    objective: str,
) -> VapiCallState:
    state = VapiCallState(
        vapi_call_id=vapi_call_id,
        status="queued",
        phone_number=phone_number,
        contact_name=contact_name,
        objective=objective,
    )
    async with _lock:
        _store[vapi_call_id] = state
    logger.info("Registered call state for %s", vapi_call_id)
    return state


async def get_call(vapi_call_id: str) -> VapiCallState | None:
    return _store.get(vapi_call_id)


async def update_status(vapi_call_id: str, status: str) -> None:
    state = _store.get(vapi_call_id)
    if not state:
        logger.warning("update_status: unknown call %s", vapi_call_id)
        return
    state.status = status
    state.updated_at = time.monotonic()


async def update_from_rest_poll(vapi_call_id: str, vapi_data: dict[str, Any]) -> None:
    """Update call state from a Vapi REST API poll response.

    The polling loop fetches the full call object every cycle. This pushes
    status and transcript into the in-memory state so the frontend sees
    live progress regardless of whether webhooks are reachable.
    """
    state = _store.get(vapi_call_id)
    if not state:
        return

    status = vapi_data.get("status")
    if status:
        state.status = status

    if not state.transcript_messages:
        messages = vapi_data.get("messages")
        if messages and isinstance(messages, list):
            state.transcript_messages = [
                {"role": m.get("role", "unknown"), "content": m.get("content") or m.get("message", "")}
                for m in messages
                if m.get("role") in ("assistant", "user")
            ]
        else:
            transcript = vapi_data.get("transcript")
            if transcript and isinstance(transcript, str) and transcript.strip():
                parsed = []
                for line in transcript.split("\n"):
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("AI: "):
                        parsed.append({"role": "assistant", "content": line[4:]})
                    elif line.startswith("User: "):
                        parsed.append({"role": "user", "content": line[6:]})
                    else:
                        parsed.append({"role": "user", "content": line})
                if parsed:
                    state.transcript_messages = parsed

    state.updated_at = time.monotonic()


async def append_transcript(vapi_call_id: str, *, role: str, text: str, is_final: bool) -> None:
    state = _store.get(vapi_call_id)
    if not state:
        return
    if is_final:
        state.transcript_messages.append({"role": role, "content": text})
        state.partial_transcript = None
    else:
        state.partial_transcript = text
    state.updated_at = time.monotonic()


async def set_conversation(vapi_call_id: str, messages: list[dict[str, Any]]) -> None:
    state = _store.get(vapi_call_id)
    if not state:
        return
    state.transcript_messages = [
        {"role": m.get("role", "unknown"), "content": m.get("content") or m.get("message", "")}
        for m in messages
        if m.get("role") in ("assistant", "user")
    ]
    state.updated_at = time.monotonic()


async def finalize_call(
    vapi_call_id: str,
    *,
    ended_reason: str | None = None,
    summary: str | None = None,
    recording_url: str | None = None,
    transcript: str | None = None,
    messages: list[dict[str, Any]] | None = None,
    duration_seconds: int | None = None,
    cost: float | None = None,
) -> None:
    state = _store.get(vapi_call_id)
    if not state:
        logger.warning("finalize_call: unknown call %s", vapi_call_id)
        return
    state.status = "ended"
    state.ended_reason = ended_reason
    state.summary = summary
    state.recording_url = recording_url
    state.duration_seconds = duration_seconds
    state.cost = cost
    if messages:
        await set_conversation(vapi_call_id, messages)
    elif transcript:
        state.transcript_messages = [{"role": "assistant", "content": transcript}]
    state.partial_transcript = None
    state.updated_at = time.monotonic()


async def find_active_by_phone(phone_number: str) -> VapiCallState | None:
    """Find the most recent non-ended call for a phone number."""
    for state in reversed(list(_store.values())):
        if state.phone_number == phone_number and state.status != "ended":
            return state
    # Fall back to most recent ended call if no active call
    for state in reversed(list(_store.values())):
        if state.phone_number == phone_number:
            return state
    return None
