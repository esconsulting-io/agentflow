"""
Shared call state store for tracking live Vapi call status.

Webhook events from Vapi upsert state here; the frontend polls it via
GET /api/v1/calls/{vapi_call_id}. Redis is the durable cross-worker store when
configured, with an in-process fallback for local/test environments.
"""

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
import time
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from tools.calls.phone import normalize_phone_number

logger = get_logger()

_store: dict[str, "VapiCallState"] = {}
_lock = asyncio.Lock()
_last_local_prune_at = 0.0


def _env_positive_int(name: str, default: int) -> int:
    try:
        parsed = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return max(1, parsed)


_ACTIVE_TTL_SECONDS = _env_positive_int("VAPI_CALL_STATE_ACTIVE_TTL_SECONDS", 86400)
_TERMINAL_TTL_SECONDS = _env_positive_int("VAPI_CALL_STATE_TERMINAL_TTL_SECONDS", 604800)
_LOCAL_PRUNE_INTERVAL_SECONDS = 60
_MAX_PHONE_INDEX_RESULTS = 50
_TERMINAL_STATUSES = frozenset({"ended", "error", "failed", "completed", "busy", "no_answer", "cancelled"})


def _redis_key_segment(value: str | None) -> str:
    normalized = str(value or "dev").strip().lower()
    segment = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in normalized)
    return segment or "dev"


def _namespace() -> str:
    return _redis_key_segment(os.getenv("ENVIRONMENT", "dev"))


def _state_key(vapi_call_id: str) -> str:
    return f"agentflow:{_namespace()}:vapi_call:state:{vapi_call_id}"


def _phone_index_key(tenant_id: str, phone_number: str) -> str:
    return f"agentflow:{_namespace()}:vapi_call:phone:{_redis_key_segment(tenant_id)}:{phone_number}"


def is_terminal_status(status: str | None) -> bool:
    return str(status or "").strip().lower() in _TERMINAL_STATUSES


def _should_ignore_status_update(current_status: str | None, incoming_status: str | None) -> bool:
    return is_terminal_status(current_status) and not is_terminal_status(incoming_status)


def _ttl_for_state(state: "VapiCallState") -> int:
    return _TERMINAL_TTL_SECONDS if is_terminal_status(state.status) else _ACTIVE_TTL_SECONDS


async def _get_redis() -> Any | None:
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


def _decode_redis_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


@dataclass
class VapiCallState:
    vapi_call_id: str
    status: str  # queued, ringing, in-progress, ended, error
    phone_number: str
    tenant_id: str
    user_id: str
    contact_name: str | None
    objective: str
    tool_call_id: str | None = None
    conversation_id: str | None = None
    root_call_id: str | None = None
    transcript_messages: list[dict[str, Any]] = field(default_factory=list)
    partial_transcript: str | None = None
    summary: str | None = None
    recording_url: str | None = None
    ended_reason: str | None = None
    duration_seconds: int | None = None
    cost: float | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    _last_result_delta_signature: str | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "call_id": self.vapi_call_id,
            "vapi_call_id": self.vapi_call_id,
            "status": self.status,
            "live": not is_terminal_status(self.status),
            "status_path": f"/api/v1/calls/{self.vapi_call_id}",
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

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "vapi_call_id": self.vapi_call_id,
            "status": self.status,
            "phone_number": self.phone_number,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "contact_name": self.contact_name,
            "objective": self.objective,
            "tool_call_id": self.tool_call_id,
            "conversation_id": self.conversation_id,
            "root_call_id": self.root_call_id,
            "transcript_messages": self.transcript_messages,
            "partial_transcript": self.partial_transcript,
            "summary": self.summary,
            "recording_url": self.recording_url,
            "ended_reason": self.ended_reason,
            "duration_seconds": self.duration_seconds,
            "cost": self.cost,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "_last_result_delta_signature": self._last_result_delta_signature,
        }

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> "VapiCallState":
        """Reconstruct a ``VapiCallState`` from a Redis/local-store payload.

        Writers route ``phone_number`` through :func:`normalize_phone_number`, so
        stored values are always strict E.164. Re-normalize on read so corrupt
        or pre-normalization blobs surface as ``ToolError`` for the caller (the
        Redis load path treats that as malformed state and discards the row).
        """
        transcript_messages = data.get("transcript_messages")
        if not isinstance(transcript_messages, list):
            transcript_messages = []
        transcript_messages = normalized_messages(transcript_messages)

        duration_seconds = data.get("duration_seconds")
        if duration_seconds is not None:
            with contextlib.suppress(TypeError, ValueError):
                duration_seconds = int(duration_seconds)
        if not isinstance(duration_seconds, int):
            duration_seconds = None

        cost = data.get("cost")
        if cost is not None:
            with contextlib.suppress(TypeError, ValueError):
                cost = float(cost)
        if not isinstance(cost, float):
            cost = None

        phone_number = normalize_phone_number(
            str(data.get("phone_number") or ""),
            tool_name="call_state.from_storage_dict",
        )

        now = time.time()
        state = cls(
            vapi_call_id=str(data["vapi_call_id"]),
            status=str(data.get("status") or "queued"),
            phone_number=phone_number,
            tenant_id=str(data.get("tenant_id") or ""),
            user_id=str(data.get("user_id") or ""),
            contact_name=data.get("contact_name"),
            objective=str(data.get("objective") or ""),
            tool_call_id=data.get("tool_call_id"),
            conversation_id=data.get("conversation_id"),
            root_call_id=data.get("root_call_id"),
            transcript_messages=transcript_messages,
            partial_transcript=data.get("partial_transcript"),
            summary=data.get("summary"),
            recording_url=data.get("recording_url"),
            ended_reason=data.get("ended_reason"),
            duration_seconds=duration_seconds,
            cost=cost,
            created_at=_coerce_timestamp(data.get("created_at"), default=now),
            updated_at=_coerce_timestamp(data.get("updated_at"), default=now),
        )
        state._last_result_delta_signature = data.get("_last_result_delta_signature")
        return state

    def to_live_output(self) -> dict[str, Any]:
        transcript = join_transcript(self.transcript_messages)
        if self.partial_transcript:
            partial_line = f"partial: {self.partial_transcript}"
            transcript = f"{transcript}\n{partial_line}" if transcript else partial_line
        return {
            "type": "tool_result_delta",
            "result_type": "vapi_call_transcript",
            "live": not is_terminal_status(self.status),
            "call_id": self.vapi_call_id,
            "vapi_call_id": self.vapi_call_id,
            "status": self.status,
            "status_path": f"/api/v1/calls/{self.vapi_call_id}",
            "phone_number": self.phone_number,
            "contact_name": self.contact_name,
            "objective": self.objective,
            "transcript_messages": list(self.transcript_messages),
            "partial_transcript": self.partial_transcript,
            "transcript": transcript,
            "summary": self.summary,
            "recording_url": self.recording_url,
            "ended_reason": self.ended_reason,
            "duration_seconds": self.duration_seconds,
            "cost": self.cost,
        }


async def _remember_local_state(state: VapiCallState) -> None:
    async with _lock:
        _store[state.vapi_call_id] = state
        _prune_local_store_locked(time.time())


async def _write_phone_index(redis: Any, phone_index_key: str, vapi_call_id: str, updated_at: float) -> None:
    pipeline_factory = getattr(redis, "pipeline", None)
    if callable(pipeline_factory):
        pipeline = pipeline_factory(transaction=True)
        pipeline.zadd(phone_index_key, {vapi_call_id: updated_at})
        pipeline.expire(phone_index_key, _TERMINAL_TTL_SECONDS)
        result = pipeline.execute()
        if asyncio.iscoroutine(result):
            await result
        return

    await asyncio.gather(
        redis.zadd(phone_index_key, {vapi_call_id: updated_at}),
        redis.expire(phone_index_key, _TERMINAL_TTL_SECONDS),
    )


async def _save_state_to_redis(state: VapiCallState) -> None:
    redis = await _get_redis()
    if redis is None:
        return

    try:
        payload = json.dumps(state.to_storage_dict(), sort_keys=True, default=str)
        ttl = _ttl_for_state(state)
        await redis.setex(_state_key(state.vapi_call_id), ttl, payload)
        if state.tenant_id and state.phone_number:
            phone_index_key = _phone_index_key(state.tenant_id, state.phone_number)
            await _write_phone_index(redis, phone_index_key, state.vapi_call_id, state.updated_at)
    except Exception as exc:  # noqa: BLE001 - Redis is optional; local fallback remains usable
        logger.warning(
            f"Failed to persist Vapi call state for {state.vapi_call_id} to Redis",
            data={"vapi_call_id": state.vapi_call_id, "error": redact_text(str(exc), max_chars=512)},
        )


async def _load_state_from_redis(vapi_call_id: str, *, remember_local: bool = True) -> VapiCallState | None:
    redis = await _get_redis()
    if redis is None:
        return None

    try:
        raw = await redis.get(_state_key(vapi_call_id))
    except Exception as exc:  # noqa: BLE001 - Redis outages fall through to local fallback
        logger.debug(f"Failed to load Vapi call state {vapi_call_id} from Redis: {redact_text(str(exc))}")
        return None
    if raw is None:
        return None

    try:
        payload = json.loads(_decode_redis_text(raw))
        if not isinstance(payload, dict):
            raise ValueError("Redis call state payload is not an object")
        state = VapiCallState.from_storage_dict(payload)
    except Exception as exc:  # noqa: BLE001 - malformed state should not break polling
        logger.warning(
            f"Discarding malformed Redis Vapi call state for {vapi_call_id}",
            data={"vapi_call_id": vapi_call_id, "error": redact_text(str(exc), max_chars=512)},
        )
        with contextlib.suppress(Exception):
            await redis.delete(_state_key(vapi_call_id))
        return None

    if remember_local:
        await _remember_local_state(state)
    return state


async def _load_state(vapi_call_id: str) -> VapiCallState | None:
    async with _lock:
        _prune_local_store_locked(time.time())
        local_state = _store.get(vapi_call_id)

    redis_state = await _load_state_from_redis(vapi_call_id, remember_local=False)
    if redis_state and local_state and local_state.updated_at > redis_state.updated_at:
        return local_state

    state = redis_state or local_state
    if state:
        await _remember_local_state(state)
    return state


def _prune_local_store_locked(now: float) -> None:
    global _last_local_prune_at  # noqa: PLW0603
    if now - _last_local_prune_at < _LOCAL_PRUNE_INTERVAL_SECONDS:
        return
    _last_local_prune_at = now

    expired_ids = [call_id for call_id, state in _store.items() if now - state.updated_at > _ttl_for_state(state)]
    for call_id in expired_ids:
        _store.pop(call_id, None)


async def _commit_state(state: VapiCallState, *, persist_live_delta: bool = True) -> None:
    await _remember_local_state(state)
    if persist_live_delta:
        await _persist_live_result_delta(state)
    await _save_state_to_redis(state)


def _coerce_timestamp(value: Any, *, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalized_messages(messages: list[Any]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "unknown")
        if role not in ("assistant", "user"):
            continue
        content = message.get("content") or message.get("message") or ""
        content = content if isinstance(content, str) else str(content)
        if not content.strip():
            continue
        normalized.append({"role": role, "content": content})
    return normalized


def join_transcript(messages: list[dict[str, Any]]) -> str:
    """Join transcript turns into ``"role: content"`` lines, skipping empty content.

    The empty-content skip keeps this string in agreement with the structured
    ``transcript_messages`` list produced by :func:`normalized_messages`.
    """
    return "\n".join(
        f"{m.get('role', 'unknown')}: {m.get('content', '')}" for m in messages if str(m.get("content") or "").strip()
    )


def _parse_vapi_datetime(value: Any) -> datetime:
    raw = str(value)
    normalized = raw[:-1] + "+00:00" if raw.upper().endswith("Z") else raw
    return datetime.fromisoformat(normalized)


def duration_seconds_from_vapi_data(vapi_data: dict[str, Any]) -> int | None:
    started_at = vapi_data.get("startedAt")
    ended_at = vapi_data.get("endedAt")
    if not started_at or not ended_at:
        return None
    try:
        start = _parse_vapi_datetime(started_at)
        end = _parse_vapi_datetime(ended_at)
        return max(0, int((end - start).total_seconds()))
    except (TypeError, ValueError):
        return None


async def register_call(
    vapi_call_id: str,
    *,
    phone_number: str,
    tenant_id: str,
    user_id: str,
    contact_name: str | None,
    objective: str,
    tool_call_id: str | None = None,
    conversation_id: str | None = None,
    root_call_id: str | None = None,
) -> VapiCallState:
    now = time.time()
    state = VapiCallState(
        vapi_call_id=vapi_call_id,
        status="queued",
        phone_number=normalize_phone_number(phone_number, tool_name="make_call"),
        tenant_id=tenant_id,
        user_id=user_id,
        contact_name=contact_name,
        objective=objective,
        tool_call_id=tool_call_id,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        created_at=now,
        updated_at=now,
    )
    logger.info(f"Registered call state for {vapi_call_id}")
    await _commit_state(state)
    return state


async def get_call(vapi_call_id: str) -> VapiCallState | None:
    return await _load_state(vapi_call_id)


async def update_status(vapi_call_id: str, status: str) -> None:
    if not str(status or "").strip():
        return
    state = await _load_state(vapi_call_id)
    if not state:
        logger.warning(f"update_status: unknown call {vapi_call_id}")
        return
    if _should_ignore_status_update(state.status, status):
        logger.info(f"Ignoring non-terminal status update for terminal call {vapi_call_id}: {status}")
        return
    state.status = str(status)
    state.updated_at = time.time()
    await _commit_state(state)


async def update_from_rest_poll(vapi_call_id: str, vapi_data: dict[str, Any]) -> None:
    """Update call state from a Vapi REST API poll response.

    The polling loop fetches the full call object every cycle. This pushes
    status and transcript into the in-memory state so the frontend sees
    live progress regardless of whether webhooks are reachable.
    """
    state = await _load_state(vapi_call_id)
    if not state:
        return

    status = vapi_data.get("status")
    if status:
        if _should_ignore_status_update(state.status, status):
            logger.info(f"Ignoring non-terminal REST status update for terminal call {vapi_call_id}: {status}")
        else:
            state.status = status

    messages = vapi_data.get("messages")
    if messages and isinstance(messages, list):
        filtered = normalized_messages(messages)
        if len(filtered) > len(state.transcript_messages):
            state.transcript_messages = filtered

    ended_reason = vapi_data.get("endedReason")
    if ended_reason:
        state.ended_reason = str(ended_reason)
    summary = vapi_data.get("summary")
    if summary:
        state.summary = str(summary)
    recording_url = vapi_data.get("recordingUrl")
    if recording_url:
        state.recording_url = str(recording_url)
    duration = duration_seconds_from_vapi_data(vapi_data)
    if duration is not None:
        state.duration_seconds = duration
    cost = vapi_data.get("cost")
    if cost is not None:
        with contextlib.suppress(TypeError, ValueError):
            state.cost = float(cost)

    state.updated_at = time.time()
    await _commit_state(state)


async def append_transcript(vapi_call_id: str, *, role: str, text: str, is_final: bool) -> None:
    state = await _load_state(vapi_call_id)
    if not state:
        return
    if is_final:
        if text.strip():
            state.transcript_messages.append({"role": role, "content": text})
        state.partial_transcript = None
    else:
        state.partial_transcript = text
    state.updated_at = time.time()
    await _commit_state(state)


async def set_conversation(vapi_call_id: str, messages: list[dict[str, Any]]) -> None:
    state = await _load_state(vapi_call_id)
    if not state:
        return
    state.transcript_messages = normalized_messages(messages)
    state.updated_at = time.time()
    await _commit_state(state)


async def finalize_call(
    vapi_call_id: str,
    *,
    ended_reason: str | None = None,
    summary: str | None = None,
    recording_url: str | None = None,
    messages: list[dict[str, Any]] | None = None,
    duration_seconds: int | None = None,
    cost: float | None = None,
) -> None:
    state = await _load_state(vapi_call_id)
    if not state:
        logger.warning(f"finalize_call: unknown call {vapi_call_id}")
        return
    state.status = "ended"
    if ended_reason is not None:
        state.ended_reason = ended_reason
    if summary is not None:
        state.summary = summary
    if recording_url is not None:
        state.recording_url = recording_url
    if duration_seconds is not None:
        state.duration_seconds = duration_seconds
    if cost is not None:
        state.cost = cost
    if messages:
        state.transcript_messages = normalized_messages(messages)
    state.partial_transcript = None
    state.updated_at = time.time()
    await _commit_state(state)


async def find_active_by_phone(
    phone_number: str,
    *,
    tenant_id: str,
    user_id: str | None = None,
) -> VapiCallState | None:
    """Find the most recent scoped call for a phone number, preferring live calls.

    Raises:
        ToolError: if ``phone_number`` is not a valid E.164 number. Callers should
            surface this as a bad-input response (HTTP 400) and reserve a ``None``
            return value for the genuine not-found case.
    """

    def _matches_scope(state: VapiCallState) -> bool:
        if state.tenant_id != tenant_id:
            return False
        return user_id is None or state.user_id == user_id

    phone_key = normalize_phone_number(phone_number, tool_name="lookup_call_by_phone")
    redis_states = await _load_states_by_phone_from_redis(phone_key, tenant_id)
    async with _lock:
        _prune_local_store_locked(time.time())
        local_states = list(_store.values())

    states_by_id = {state.vapi_call_id: state for state in redis_states}
    for state in local_states:
        existing = states_by_id.get(state.vapi_call_id)
        if existing is None or state.updated_at > existing.updated_at:
            states_by_id[state.vapi_call_id] = state

    scoped = [state for state in states_by_id.values() if state.phone_number == phone_key and _matches_scope(state)]
    scoped.sort(key=lambda state: state.updated_at, reverse=True)

    for state in scoped:
        if not is_terminal_status(state.status):
            return state
    if scoped:
        return scoped[0]
    return None


async def _load_states_by_phone_from_redis(phone_key: str, tenant_id: str) -> list[VapiCallState]:
    redis = await _get_redis()
    if redis is None:
        return []

    index_key = _phone_index_key(tenant_id, phone_key)
    try:
        call_ids = await redis.zrevrange(index_key, 0, _MAX_PHONE_INDEX_RESULTS - 1)
    except Exception as exc:  # noqa: BLE001 - Redis outages fall through to local fallback
        logger.debug(f"Failed to read Vapi call phone index from Redis: {redact_text(str(exc))}")
        return []

    states: list[VapiCallState] = []
    stale_ids: list[str] = []
    for raw_call_id in call_ids or []:
        call_id = _decode_redis_text(raw_call_id)
        state = await _load_state(call_id)
        if state:
            states.append(state)
        else:
            stale_ids.append(call_id)

    if stale_ids:
        with contextlib.suppress(Exception):
            await redis.zrem(index_key, *stale_ids)
    return states


async def _persist_live_result_delta(state: VapiCallState) -> bool:
    if not state.conversation_id or not state.tool_call_id:
        return False

    output = state.to_live_output()
    signature = json.dumps(output, sort_keys=True, default=str)
    if signature == state._last_result_delta_signature:
        return False

    try:
        from framework.tools.progress import TOOL_RESULT_DELTA_CONTENT_TYPE, persist_live_stream_delta

        updated = await persist_live_stream_delta(
            output,
            content_type=TOOL_RESULT_DELTA_CONTENT_TYPE,
            call_id=state.tool_call_id,
            conversation_id=state.conversation_id,
            tool_name="make_call",
        )
        if updated:
            state._last_result_delta_signature = signature
            return True
    except Exception as exc:  # noqa: BLE001 - live transcript persistence is best-effort
        logger.warning(
            f"Failed to persist live Vapi call result delta for {state.vapi_call_id}",
            data={
                "vapi_call_id": state.vapi_call_id,
                "tool_call_id": state.tool_call_id,
                "conversation_id": state.conversation_id,
                "error": redact_text(str(exc), max_chars=512),
            },
        )
    return False
