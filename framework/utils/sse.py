"""
Server-Sent Events (SSE) Utilities

Centralized SSE streaming implementation for consistent event streaming
across all AgentFlow endpoints. Combines safe serialization, proper headers,
and standard SSE features.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import inspect
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any
import uuid

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from framework.artifacts.progress import ARTIFACT_RESULT_DELTA_CONTENT_TYPE, ArtifactResultDelta
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.context_usage import public_context_usage_from_metrics
from framework.logging.enhanced_logger import get_logger
from framework.observability.request_debug import DEBUG_CAPTURE_METRIC_KEY
from framework.security.redaction import redact_text
from framework.services.agent_chat_error_classifier import (
    AGENT_CHAT_ERROR_CATEGORIES,
    ERROR_CLASSIFICATION_KEYS,
    TOOL_FAILURE_USER_MESSAGE,
    enrich_error_info,
)
from framework.services.artifact_draft_projection import LiveDraftWithholder
from framework.utils.async_tasks import fire_and_forget
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()

if TYPE_CHECKING:  # pragma: no cover
    from framework.models.executable import Event


def event_to_base_dict(event: "Event") -> dict[str, Any]:
    """
    Convert an Event to a JSON-ready dict (shared between SSE + non-stream collection).

    Intentionally excludes UI enrichment; use event_to_public_dict for the
    client-facing SSE/non-stream shape.
    """
    return {
        "type": event.type.value,
        "call_id": event.call_id,
        "parent_call_id": event.parent_call_id,
        "root_call_id": event.root_call_id,
        "content": _serialize_event_content(event.content),
        "timestamp": event.timestamp.isoformat(),
        "seq": event.seq,  # Sequence number for deterministic ordering
        "metadata": (
            {
                "icon": event.metadata.icon,
                "display_name": event.metadata.display_name,
                "description": event.metadata.description,
                "show_prompt_to_user": event.metadata.show_prompt_to_user,
                "show_in_timeline": event.metadata.show_in_timeline,
                "show_in_panel": event.metadata.show_in_panel,
                "source_type": event.metadata.source_type,
                # Include additional data (e.g., reflection metadata)
                **(event.metadata.additional_data if hasattr(event.metadata, "additional_data") else {}),
            }
            if event.metadata
            else None
        ),
    }


def _serialize_event_content(content: Any) -> Any:
    if isinstance(content, dict) and content.get("type") == ARTIFACT_RESULT_DELTA_CONTENT_TYPE:
        return ArtifactResultDelta.model_validate(content).model_dump(mode="json", exclude_none=True)
    return safe_json_serialize(content)


def _normalize_content_type(content_type: str | None, content: Any) -> str:
    """Normalize event content_type to the public API values clients expect."""
    if content_type and content_type.lower() in ["dict", "list"]:
        return "json"
    if content_type:
        return content_type.lower()
    if isinstance(content, (dict, list)):
        return "json"
    return "text"


_PRIMARY_CUSTOM_METRIC_METADATA_KEYS = (
    "primary_provider",
    "primary_model",
    "primary_requested_model",
    "primary_resolved_model",
    "primary_served_model",
    "primary_input_tokens",
    "primary_output_tokens",
    "primary_total_tokens",
    "primary_cache_read_tokens",
    "primary_cache_creation_tokens",
    "primary_input_cost_usd",
    "primary_output_cost_usd",
    "primary_cached_cost_usd",
    "primary_cache_write_cost_usd",
    "primary_total_cost_usd",
    "primary_context_window_size",
    "primary_context_usage_percentage",
    "primary_reasoning_effort",
    "primary_pricing_basis",
)
_PRIMARY_CUSTOM_METRIC_STRING_KEYS = {
    "primary_provider",
    "primary_model",
    "primary_requested_model",
    "primary_resolved_model",
    "primary_served_model",
    "primary_reasoning_effort",
}
_PRIMARY_CUSTOM_METRIC_COST_KEYS = {
    "primary_input_cost_usd",
    "primary_output_cost_usd",
    "primary_cached_cost_usd",
    "primary_cache_write_cost_usd",
    "primary_total_cost_usd",
}
_PRIMARY_CUSTOM_METRIC_OBJECT_KEYS = {"primary_pricing_basis"}
_CANONICAL_COST_PATTERN = re.compile(r"^(?:0|[1-9]\d*)(?:\.\d+)?$")
_MCP_CONNECTION_REQUIREMENTS = {
    "MCP_AUTH_REQUIRED": ("missing_credential", True),
    # Reauth can be retry-safe from the connect prompt or unsafe after an MCP tool's stale token.
    "MCP_REAUTH_REQUIRED": ("reauth_required", None),
}


def _public_mcp_connection_details(error_type: object, details: object) -> dict[str, str | bool] | None:
    """Expose only the current user-OAuth connection contract to SDK recovery clients."""
    if type(error_type) is not str or type(details) is not dict:
        return None
    requirement = _MCP_CONNECTION_REQUIREMENTS.get(error_type)
    if requirement is None:
        return None
    expected_reason, expected_resume_safe = requirement

    reason = details.get("reason")
    if type(reason) is not str:
        return None
    resume_safe = details.get("resume_safe")
    if (
        type(details.get("auth_type")) is not str
        or details["auth_type"] != "oauth"
        or type(details.get("credential_scope")) is not str
        or details["credential_scope"] != "user"
        or reason != expected_reason
        or type(resume_safe) is not bool
        or (expected_resume_safe is not None and resume_safe is not expected_resume_safe)
    ):
        return None

    server_id = details.get("server_id")
    server_name = details.get("server_name")
    if type(server_id) is not str or not server_id or type(server_name) is not str or not server_name:
        return None

    return {
        "auth_type": "oauth",
        "credential_scope": "user",
        "reason": reason,
        "resume_safe": resume_safe,
        "server_id": redact_text(server_id),
        "server_name": redact_text(server_name),
    }


def event_to_public_dict(event: "Event") -> dict[str, Any]:
    """Convert an Event to the enriched JSON shape used by both SSE and non-stream responses."""
    from framework.models.executable import USER_INTERACTION_EVENT_TYPES

    event_data = event_to_base_dict(event)
    error_content = event_data.get("content") if event_data["type"] == "error" else None
    category = error_content.get("error_category") if isinstance(error_content, dict) else None
    if isinstance(error_content, dict):
        content = error_content
        if not isinstance(category, str) or category not in AGENT_CHAT_ERROR_CATEGORIES or category == "internal_error":
            content = enrich_error_info(error_content, request_id=event.root_call_id or event.call_id)
        # Known classifications approve the public message, never nested diagnostics.
        # The original event retains detailed feedback for the agent.
        event_data["content"] = {
            key: content[key]
            for key in ("error_id", "error_type", "error_message", "tool_name", *ERROR_CLASSIFICATION_KEYS)
            if key in content
        }
        mcp_details = _public_mcp_connection_details(content.get("error_type"), content.get("details"))
        if mcp_details is not None:
            event_data["content"]["details"] = mcp_details
        if content.get("error_category") == "tool_failure":
            event_data["content"]["error_message"] = TOOL_FAILURE_USER_MESSAGE
    if event.metadata:
        md = event_data.get("metadata") or {}
        custom = event.content.get("custom_metrics", {}) if isinstance(event.content, dict) else {}
        md.update(_primary_custom_metric_metadata(custom))
        md.update(
            {
                "content_type": _normalize_content_type(
                    event.metadata.content_type,
                    event.content,
                ),
                "icon_color": event.metadata.icon_color,
                "animation_type": event.metadata.animation_type,
            }
        )
        event_data["metadata"] = md
    executable_type = event.metadata.additional_data.get("executable_type") if event.metadata else None
    delegated = event._withhold_artifact_snapshots or (
        executable_type == "sub_agent" and event.parent_call_id is not None
    )
    if delegated and event.type not in USER_INTERACTION_EVENT_TYPES:
        from framework.artifacts.child_drafts import withhold_artifact_drafts

        for field in ("content", "metadata"):
            event_data[field] = withhold_artifact_drafts(event_data.get(field), frozenset(), historical_snapshots=True)
    return event_data


def is_trace_phase_public_event(event: "Event") -> bool:
    """Return true for hidden internal trace-phase events."""
    additional_data = getattr(getattr(event, "metadata", None), "additional_data", None)
    return isinstance(additional_data, dict) and additional_data.get("trace_phase") is True


def _primary_custom_metric_metadata(custom_metrics: Any) -> dict[str, Any]:
    if not isinstance(custom_metrics, dict):
        return {}
    metadata: dict[str, Any] = {}
    # Streaming must stay resilient: malformed diagnostic metric values are
    # logged and dropped instead of failing the customer-visible response.
    for key in _PRIMARY_CUSTOM_METRIC_METADATA_KEYS:
        if key not in custom_metrics:
            continue
        value = custom_metrics[key]
        if key in _PRIMARY_CUSTOM_METRIC_OBJECT_KEYS:
            if isinstance(value, dict):
                metadata[key] = safe_json_serialize(value)
            elif value is not None:
                _log_invalid_primary_custom_metric(key, value)
            continue
        if key in _PRIMARY_CUSTOM_METRIC_STRING_KEYS:
            if isinstance(value, str) and value.strip():
                metadata[key] = value
            elif value is not None:
                _log_invalid_primary_custom_metric(key, value)
            continue
        if key in _PRIMARY_CUSTOM_METRIC_COST_KEYS and isinstance(value, str):
            if _CANONICAL_COST_PATTERN.fullmatch(value):
                metadata[key] = value
            else:
                _log_invalid_primary_custom_metric(key, value)
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            if value is not None:
                _log_invalid_primary_custom_metric(key, value)
            continue
        metadata[key] = value
    context_usage = public_context_usage_from_metrics(custom_metrics)
    if context_usage is not None:
        metadata["primary_context_usage"] = context_usage
    if custom_metrics.get(DEBUG_CAPTURE_METRIC_KEY) is True:
        metadata[DEBUG_CAPTURE_METRIC_KEY] = True
    return metadata


def _log_invalid_primary_custom_metric(key: str, value: Any) -> None:
    logger.warning(
        "SSE public metadata rejected invalid primary custom metric",
        event="sse.public_primary_custom_metric_invalid",
        data={
            "metric_key": key,
            "metric_type": type(value).__name__,
        },
    )


_JSON_SCALAR_TYPES = (str, int, float, bool)
_MAX_JSON_CONTAINER_DEPTH = 128


def safe_json_serialize(
    obj: Any,
    *,
    _seen: set[int] | None = None,
    _depth: int = 0,
    _max_depth: int | None = 6,
) -> Any:
    """
    Safely serialize objects to JSON, handling problematic types.

    Args:
        obj: Object to serialize
        _max_depth: Nesting depth past which values become ``"<type>"`` placeholders.
            ``None`` disables the depth cap for complete wire payloads; cycle detection
            and non-JSON-native handling still apply.

    Returns:
        JSON-serializable representation of the object
    """
    # Fast path for JSON-native scalars (str/int/float/bool/None). These are
    # the vast majority of values in a typical SSE event payload and must
    # bypass the cycle bookkeeping and introspection machinery below.
    if obj is None or isinstance(obj, _JSON_SCALAR_TYPES):
        return obj

    # Reject oversized nesting explicitly; never turn partial approval arguments
    # into a seemingly valid JSON payload or exhaust the interpreter stack.
    # The root container is level one (_depth=0).
    if _depth >= _MAX_JSON_CONTAINER_DEPTH:
        raise ValueError(f"SSE JSON nesting exceeds {_MAX_JSON_CONTAINER_DEPTH} levels")

    if _seen is None:
        _seen = set()

    # Bound object introspection, not native JSON envelopes and payloads.
    if _max_depth is not None and _depth > _max_depth and type(obj) not in (dict, list, tuple, set):
        return f"<{type(obj).__name__}>"
    obj_id = id(obj)
    if obj_id in _seen:
        return f"<cycle:{type(obj).__name__}>"
    _seen.add(obj_id)
    try:
        # Handle basic JSON-serializable containers first.
        # MappingProxyType and other Mapping views are not isinstance(..., dict)
        # and must become plain dicts — deepcopy/pickle of mappingproxy fails.
        if isinstance(obj, dict):
            return {
                k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth) for k, v in obj.items()
            }
        if isinstance(obj, Mapping):
            return {
                k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth) for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple, set)):
            return [safe_json_serialize(item, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth) for item in obj]

        # Prefer Pydantic BaseModel serialization when available to avoid deep, non-serializable internals
        try:
            # Pydantic v2
            if hasattr(obj, "model_dump") and callable(obj.model_dump):
                try:
                    dumped = obj.model_dump(mode="json")
                except TypeError:
                    dumped = obj.model_dump()
                return safe_json_serialize(dumped, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth)
            # Pydantic v1
            if hasattr(obj, "dict") and callable(obj.dict):
                return safe_json_serialize(obj.dict(), _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth)
        except (json.JSONDecodeError, KeyError, TypeError):
            # Fall through to generic handling below
            pass

        # Handle async generators and other async objects
        if inspect.isasyncgen(obj):
            return f"<async_generator: {type(obj).__name__}>"
        elif inspect.iscoroutine(obj):
            return f"<coroutine: {type(obj).__name__}>"
        elif inspect.isgenerator(obj):
            return f"<generator: {type(obj).__name__}>"
        elif callable(obj):
            return f"<callable: {type(obj).__name__}>"

        # Handle complex objects
        if hasattr(obj, "__dict__"):
            try:
                # Try to convert to dict
                return {
                    k: safe_json_serialize(v, _seen=_seen, _depth=_depth + 1, _max_depth=_max_depth)
                    for k, v in obj.__dict__.items()
                }
            except (TypeError, ValueError, AttributeError):
                return f"<object: {type(obj).__name__}>"

        # Avoid exhausting arbitrary iterables (could be infinite, stateful, or expensive).
        if hasattr(obj, "__iter__") and not isinstance(obj, (str, bytes, dict, list, tuple, set)):
            return f"<iterable: {type(obj).__name__}>"

        # Try standard JSON serialization
        try:
            json.dumps(obj)
            return obj
        except (TypeError, ValueError):
            return str(obj)
    finally:
        # Treat _seen as a recursion stack, not a global visited set, so shared references
        # across siblings don't get misclassified as cycles.
        _seen.discard(obj_id)


def create_error_event(error: Exception, call_id: str | None = None) -> dict[str, Any]:
    """
    Create a standardized error event.

    Args:
        error: The exception that occurred
        call_id: Optional call ID for tracing

    Returns:
        Standardized error event dictionary
    """
    error_id = build_call_id("error")
    return {
        "type": "error",
        "call_id": call_id or error_id,
        "content": enrich_error_info(
            {
                "error_id": error_id,
                "error_message": redact_text(str(error), max_chars=500),
                "error_type": type(error).__name__,
            },
            exc=error,
            request_id=call_id or error_id,
        ),
        # Keep ISO8601 as primary to match Event.timestamp; also include unix for debugging.
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_unix": time.time(),
    }


DEFAULT_SSE_CONNECTION_TIMEOUT = 1800  # 30 minutes max for any SSE connection
DEFAULT_SSE_HEARTBEAT_INTERVAL = float(os.getenv("SSE_HEARTBEAT_INTERVAL_SECONDS", "15"))
_DISTRIBUTED_SSE_SLOT_KEY = "agentflow:sse:active_connections"
_DISTRIBUTED_SSE_SLOT_TTL_SECONDS = int(
    os.getenv("SSE_CONNECTION_SLOT_TTL_SECONDS", str(DEFAULT_SSE_CONNECTION_TIMEOUT + 300))
)

# Cap concurrent SSE streams. Redis, when configured, turns this into a
# best-effort fleet-wide cap; the local semaphore remains the per-replica guard
# and fallback when Redis is unavailable.
_MAX_SSE_CONNECTIONS = int(os.getenv("MAX_SSE_CONNECTIONS", "200"))
_MAX_SSE_CONNECTIONS_PER_TENANT = int(os.getenv("MAX_SSE_CONNECTIONS_PER_TENANT", "50"))
_MAX_SSE_CONNECTIONS_PER_USER = int(os.getenv("MAX_SSE_CONNECTIONS_PER_USER", "10"))


def _record_sse_rejection(
    reason: str, *, active: int | None = None, limit: int | None = None, tenant_id: str | None = None
) -> None:
    # Admission precedes tool context setup. Correlate through the logger's
    # request ID; keep identity out of metric tags and never probe Redis again.
    data = {"reason": reason, "active": active, "limit": limit, "tenant_id": tenant_id}
    with contextlib.suppress(Exception):
        logger.warning("SSE admission refused", event="sse.capacity_rejected", data=data)
    with contextlib.suppress(Exception):
        from framework.observability.metrics import safe_increment

        safe_increment("sse.capacity_rejected", tags=[f"reason:{reason}"], include_tenant=False)


_sse_semaphore = asyncio.Semaphore(_MAX_SSE_CONNECTIONS)
_SSELeaseToken = tuple[str, str]
_SSELeaseGroup = tuple[_SSELeaseToken, ...]
_DISTRIBUTED_SSE_RELEASE_TIMEOUT_SECONDS = 1.0

# Shutdown flag: flipped by ``mark_sse_shutting_down`` at the top of the
# lifespan teardown so new SSE requests get an immediate 503 instead of
# acquiring a slot that would be yanked out from under them.
_shutting_down = False


def _get_running_loop_or_none() -> asyncio.AbstractEventLoop | None:
    """Return the active loop without failing during interpreter teardown."""
    get_running_loop = getattr(asyncio, "get_running_loop", None)
    if get_running_loop is None:
        return None
    try:
        return get_running_loop()
    except RuntimeError:
        return None


def mark_sse_shutting_down() -> None:
    """Flip the SSE shutdown flag so ``try_acquire_sse_slot`` rejects new streams.

    Call at the top of the application shutdown path (before worker tasks
    are cancelled and before ``drain_background_tasks``) so in-flight
    streams get the full drain window while new requests fail fast.
    """
    global _shutting_down
    _shutting_down = True


# Reuse a single JSONEncoder for SSE frame serialization. ``json.dumps`` builds
# a fresh encoder on every call, which is wasted work on a per-event hot path —
# a long stream emits hundreds of frames. Payloads are pre-sanitized by
# ``safe_json_serialize`` / ``event_to_base_dict`` so the encoder only ever
# sees JSON-native types.
_SSE_JSON_ENCODER = json.JSONEncoder(
    ensure_ascii=False,
    separators=(",", ":"),
)


def _coerce_sse_id(value: Any) -> str | None:
    """Return a protocol-safe SSE id value, or None when no id is available."""
    if value is None:
        return None
    event_id = str(value).replace("\x00", "").replace("\r", "").replace("\n", "")
    return event_id or None


def _extract_sse_id(payload: Any) -> str | None:
    """Resolve the SSE frame id for dict/Event-derived payloads.

    ``event_id`` / ``sse_id`` are explicit protocol fields. ``seq`` is the
    common event cursor in AgentFlow streams, so it becomes the stable fallback
    for Event objects after ``event_to_base_dict`` and for plain dict payloads.
    """
    if not isinstance(payload, dict):
        return None
    for key in ("sse_id", "event_id"):
        event_id = _coerce_sse_id(payload.get(key))
        if event_id is not None:
            return event_id
    return _coerce_sse_id(payload.get("seq"))


def _encode_sse_frame(payload: Any) -> str:
    """Serialize a payload into an SSE frame with ``id:`` when available."""
    event_id = _extract_sse_id(payload)
    data = _SSE_JSON_ENCODER.encode(payload)
    if event_id is not None:
        return f"id: {event_id}\ndata: {data}\n\n"
    return f"data: {data}\n\n"


async def _get_sse_redis():
    from framework.utils.redis_pool import get_shared_redis

    return await get_shared_redis()


_DISTRIBUTED_SSE_ACQUIRE_SCRIPT = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[2])
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[3]) then
    if count == 0 then
        redis.call('DEL', KEYS[1])
    else
        redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
    end
    return {0, count}
end
redis.call('ZADD', KEYS[1], tonumber(ARGV[1]), ARGV[4])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
return {1, count}
"""

_DISTRIBUTED_SSE_ACQUIRE_ALL_SCRIPT = """
local now = tonumber(ARGV[1])
local stale_before = ARGV[2]
local ttl = tonumber(ARGV[3])
local acquired = {}

for i, key in ipairs(KEYS) do
    local limit = tonumber(ARGV[3 + ((i - 1) * 2) + 1])
    local lease_id = ARGV[3 + ((i - 1) * 2) + 2]
    redis.call('ZREMRANGEBYSCORE', key, '-inf', stale_before)
    local count = redis.call('ZCARD', key)
    if count >= limit then
        for acquired_index, acquired_lease_id in ipairs(acquired) do
            local acquired_key = KEYS[acquired_index]
            redis.call('ZREM', acquired_key, acquired_lease_id)
            local active_count = redis.call('ZCARD', acquired_key)
            if active_count <= 0 then
                redis.call('DEL', acquired_key)
            else
                redis.call('EXPIRE', acquired_key, ttl)
            end
        end
        if count == 0 then
            redis.call('DEL', key)
        else
            redis.call('EXPIRE', key, ttl)
        end
        return {0, i, count}
    end
    redis.call('ZADD', key, now, lease_id)
    redis.call('EXPIRE', key, ttl)
    acquired[i] = lease_id
end

return {1}
"""


async def _try_acquire_distributed_sse_slot_for_key(
    key: str, limit: int, *, reason: str, tenant_id: str | None
) -> tuple[bool, _SSELeaseToken | None]:
    """Return (allowed, lease_id)."""
    redis = await _get_sse_redis()
    if redis is None:
        return True, None
    lease_id = uuid.uuid4().hex
    now = time.time()
    stale_before = now - _DISTRIBUTED_SSE_SLOT_TTL_SECONDS
    try:
        allowed = await redis.eval(
            _DISTRIBUTED_SSE_ACQUIRE_SCRIPT,
            1,
            key,
            now,
            stale_before,
            limit,
            lease_id,
            _DISTRIBUTED_SSE_SLOT_TTL_SECONDS,
        )
    except asyncio.CancelledError:
        await _release_distributed_sse_slot((key, lease_id))
        raise
    except Exception as exc:  # noqa: BLE001 — Redis is an optional cross-process capacity mirror
        await _release_distributed_sse_slot((key, lease_id))
        logger.warning(f"Distributed SSE capacity check failed; using local capacity only: {exc}")
        return True, None
    if int(allowed[0]) == 1:
        return True, (key, lease_id)
    _record_sse_rejection(reason, active=int(allowed[1]), limit=limit, tenant_id=tenant_id)
    return False, None


async def _try_acquire_distributed_sse_slot(
    *,
    tenant_id: str | None,
    user_id: str | None,
) -> tuple[bool, _SSELeaseGroup | None]:
    """Acquire fleet-wide global and scoped SSE slots when Redis is configured.

    ``tenant_id`` / ``user_id`` are passed in explicitly because endpoint
    handlers acquire SSE slots BEFORE ``set_request_tool_context`` /
    ``set_full_context`` populates the contextvars — looking them up
    here via ``get_tenant_id()`` / ``get_user_id()`` quietly degrades
    every production call site to the global limit only, defeating the
    per-tenant and per-user caps. Pass explicit ``None`` to skip the
    scoped key (e.g. an internal cron that doesn't have a principal).
    """
    keys_and_limits: list[tuple[str, int]] = [(_DISTRIBUTED_SSE_SLOT_KEY, _MAX_SSE_CONNECTIONS)]
    if tenant_id:
        keys_and_limits.append((f"{_DISTRIBUTED_SSE_SLOT_KEY}:tenant:{tenant_id}", _MAX_SSE_CONNECTIONS_PER_TENANT))
    if tenant_id and user_id:
        keys_and_limits.append(
            (f"{_DISTRIBUTED_SSE_SLOT_KEY}:tenant:{tenant_id}:user:{user_id}", _MAX_SSE_CONNECTIONS_PER_USER)
        )

    reasons = ("global_capacity", "tenant_capacity", "user_capacity")
    redis = await _get_sse_redis()
    if redis is None:
        return True, None
    if not hasattr(redis, "register_script"):
        acquired_tokens: list[_SSELeaseToken] = []
        try:
            for index, (key, limit) in enumerate(keys_and_limits):
                allowed, token = await _try_acquire_distributed_sse_slot_for_key(
                    key, limit, reason=reasons[index], tenant_id=tenant_id
                )
                if not allowed:
                    for acquired_token in acquired_tokens:
                        await _release_distributed_sse_slot(acquired_token)
                    return False, None
                if token is not None:
                    acquired_tokens.append(token)
        except asyncio.CancelledError:
            for acquired_token in acquired_tokens:
                await _release_distributed_sse_slot(acquired_token)
            raise
        return True, tuple(acquired_tokens) if acquired_tokens else None

    now = time.time()
    stale_before = now - _DISTRIBUTED_SSE_SLOT_TTL_SECONDS
    lease_tokens = [(key, uuid.uuid4().hex) for key, _limit in keys_and_limits]
    script_args: list[Any] = [now, stale_before, _DISTRIBUTED_SSE_SLOT_TTL_SECONDS]
    for (_key, limit), (_lease_key, lease_id) in zip(keys_and_limits, lease_tokens, strict=True):
        script_args.extend((limit, lease_id))
    try:
        keys = [key for key, _limit in keys_and_limits]
        script = redis.register_script(_DISTRIBUTED_SSE_ACQUIRE_ALL_SCRIPT)
        result = await script(keys=keys, args=script_args)
    except asyncio.CancelledError:
        for token in lease_tokens:
            await _release_distributed_sse_slot(token)
        raise
    except Exception as exc:  # noqa: BLE001 — Redis is an optional cross-process capacity mirror
        for token in lease_tokens:
            await _release_distributed_sse_slot(token)
        logger.warning(f"Distributed SSE capacity check failed; using local capacity only: {exc}")
        return True, None
    allowed = (result[0] if result else 0) if isinstance(result, (list, tuple)) else result
    if int(allowed or 0) != 1:
        index = int(result[1]) - 1
        _record_sse_rejection(
            reasons[index], active=int(result[2]), limit=keys_and_limits[index][1], tenant_id=tenant_id
        )
        return False, None
    return True, tuple(lease_tokens) if lease_tokens else None


async def _release_distributed_sse_slot(lease_token: _SSELeaseToken) -> bool:
    redis = await _get_sse_redis()
    if redis is None:
        return True
    key, lease_id = lease_token
    try:
        await redis.zrem(key, lease_id)
    except Exception as exc:  # noqa: BLE001 — caller may need to fail closed
        logger.warning(f"Distributed SSE slot release failed: {exc}")
        return False
    try:
        active_count = int(await redis.zcard(key))
        if active_count <= 0:
            await redis.delete(key)
        else:
            await redis.expire(key, _DISTRIBUTED_SSE_SLOT_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001 — stale-lease cleanup is the backstop
        logger.warning(f"Distributed SSE slot cleanup failed after release: {exc}")
    return True


async def _release_distributed_sse_slots(lease_tokens: _SSELeaseGroup) -> None:
    """Best-effort bounded cleanup for one lease's exact Redis tokens."""
    try:
        async with asyncio.timeout(_DISTRIBUTED_SSE_RELEASE_TIMEOUT_SECONDS):
            for lease_token in lease_tokens:
                await _release_distributed_sse_slot(lease_token)
    except asyncio.TimeoutError:
        logger.warning(
            "Distributed SSE slot release timed out; stale leases will expire by TTL",
            event="sse.distributed_slot_release_timeout",
            data={"lease_count": len(lease_tokens)},
        )


def _schedule_distributed_sse_slot_release(lease_tokens: _SSELeaseGroup) -> asyncio.Task[Any] | None:
    """Detach Redis cleanup from stream cancellation while keeping shutdown drain aware of it."""
    if not lease_tokens or _get_running_loop_or_none() is None:
        return None
    cleanup = _release_distributed_sse_slots(lease_tokens)
    try:
        return fire_and_forget(cleanup, description="distributed SSE slot release")
    except RuntimeError:
        cleanup.close()
        return None


@dataclass(slots=True)
class SseSlotLease:
    """Identity-bearing ownership of one local slot and its exact Redis leases."""

    semaphore: asyncio.Semaphore
    distributed_tokens: _SSELeaseGroup = ()
    _released: bool = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        """Release local capacity exactly once and detach bounded Redis cleanup.

        The idempotence decision and semaphore release contain no await points,
        so concurrent callers cannot increment local capacity twice. Redis
        cleanup is intentionally best effort: it is cancellation-independent,
        bounded, and backed by the distributed lease TTL.
        """
        if self._released:
            return
        self._released = True
        self.semaphore.release()
        _schedule_distributed_sse_slot_release(self.distributed_tokens)


async def try_acquire_sse_slot(
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> SseSlotLease | None:
    """Non-blocking attempt to reserve an SSE connection slot.

    Returns an identity-bearing lease if a slot was acquired (caller MUST
    ensure the response eventually releases it). Returns None at capacity, or
    immediately if the process is shutting down so new requests get a 503
    instead of racing the drain window.

    Endpoint handlers MUST pass ``tenant_id`` and ``user_id`` explicitly
    — slot acquisition runs before ``set_request_tool_context`` /
    ``set_full_context``, so the tool-context fallback below is only a
    safety net for callers that genuinely run after context is set
    (some test paths, internal cron). Without explicit IDs the per-
    tenant and per-user caps silently degrade to global-only enforcement.
    """
    if _shutting_down:
        _record_sse_rejection("shutting_down", tenant_id=tenant_id)
        return None
    try:
        acquired_semaphore = _sse_semaphore
        await asyncio.wait_for(acquired_semaphore.acquire(), timeout=0.01)
    except asyncio.TimeoutError:
        _record_sse_rejection("local_capacity", limit=_MAX_SSE_CONNECTIONS, tenant_id=tenant_id)
        return None
    resolved_tenant = tenant_id if tenant_id is not None else get_tenant_id()
    resolved_user = user_id if user_id is not None else get_user_id()
    try:
        allowed, lease_ids = await _try_acquire_distributed_sse_slot(
            tenant_id=resolved_tenant,
            user_id=resolved_user,
        )
    except BaseException:
        acquired_semaphore.release()
        raise
    if not allowed:
        acquired_semaphore.release()
        return None
    return SseSlotLease(
        semaphore=acquired_semaphore,
        distributed_tokens=lease_ids or (),
    )


async def acquire_sse_slot_or_503(
    *,
    tenant_id: str | None,
    user_id: str | None,
    acquire: Callable[..., Awaitable[SseSlotLease | None]] = try_acquire_sse_slot,
) -> SseSlotLease:
    lease = await acquire(tenant_id=tenant_id, user_id=user_id)
    if lease is None:
        raise HTTPException(status_code=503, detail="Server at streaming capacity")
    return lease


class _LeaseOwnedStreamingResponse(StreamingResponse):
    """StreamingResponse that releases capacity even when ASGI setup fails."""

    def __init__(self, *args: Any, sse_lease: SseSlotLease | None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._sse_lease = sse_lease

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._sse_lease is not None:
                self._sse_lease.release()


def create_sse_response(
    event_generator: AsyncIterator[Any],
    retry_timeout: int = 5000,
    connection_timeout: int = DEFAULT_SSE_CONNECTION_TIMEOUT,
    cancel_on_disconnect: bool = True,
    heartbeat_interval: float = DEFAULT_SSE_HEARTBEAT_INTERVAL,
    sse_lease: SseSlotLease | None = None,
    include_trace_phases: bool = False,
) -> StreamingResponse:
    """
    Create a Server-Sent Events (SSE) response from an event generator.

    This function provides a centralized, production-ready SSE implementation with:
    - Proper SSE media type and headers
    - Safe JSON serialization
    - Consistent error handling
    - Retry configuration

    Args:
        event_generator: Async generator yielding Event objects or other data
        retry_timeout: Client retry timeout in milliseconds (default: 5000)
        connection_timeout: Max connection duration in seconds
        cancel_on_disconnect: When true, cancel the tracked root call if the
            client disconnects. Set false only for streams backed by detached
            background execution that should continue after navigation.
        sse_lease: Exact capacity lease owned by this response. Omit only when
            the caller did not acquire managed SSE capacity.
        include_trace_phases: When true, include internal trace-phase diagnostic
            events in the public SSE stream.

    Returns:
        StreamingResponse configured for SSE
    """
    cancelled_error = asyncio.CancelledError
    timeout_error = asyncio.TimeoutError

    async def sse_event_stream():
        """Convert events to proper SSE format."""
        _sse_metrics: Any | None = None
        _sse_start = time.perf_counter()

        connection_start = time.monotonic()
        seq = 0  # fallback sequencing for non-Event payloads only
        last_emitted_seq: int | None = None
        last_root_call_id: str | None = None  # track for error event attribution
        pump_task: asyncio.Task[None] | None = None

        def _release_slot_once() -> None:
            if sse_lease is not None:
                sse_lease.release()

        def _record_sse_metric(method_name: str, *args: Any, **kwargs: Any) -> None:
            if _sse_metrics is None:
                return
            with contextlib.suppress(Exception):
                getattr(_sse_metrics, method_name)(*args, **kwargs)

        async def _handle_stream_disconnect() -> None:
            """Best-effort cleanup when the client disconnects.

            Admin wildcard (no owner kwargs) is correct here: this handler is
            cancelling the very call_id it opened the stream with, so there's
            no cross-tenant risk. Re-reading ContextVars at disconnect time
            would be fragile — FastAPI may have torn them down by the time
            the async generator observes the cancel.
            """
            if cancel_on_disconnect and last_root_call_id:
                try:
                    from framework.cancellation import cancel_call

                    await cancel_call(last_root_call_id)
                    logger.info(f"Cancelled agent execution {last_root_call_id} on client disconnect")
                except (ValueError, TypeError, RuntimeError):
                    pass
            if hasattr(event_generator, "aclose"):
                with contextlib.suppress(Exception):
                    await event_generator.aclose()

        def _record_emitted_seq(value: Any) -> None:
            nonlocal last_emitted_seq
            if isinstance(value, int) and not isinstance(value, bool):
                last_emitted_seq = value if last_emitted_seq is None else max(last_emitted_seq, value)

        def _next_terminal_seq() -> int:
            return (last_emitted_seq + 1) if last_emitted_seq is not None else seq

        try:
            # Lazy imports avoid circular import at module import time:
            # framework.models.executable -> framework.utils.serialization -> framework.utils.sse
            from framework.models.executable import Event

            try:
                from framework.observability.metrics import MetricsClient as _SSEMetrics

                _sse_metrics = _SSEMetrics.get()
                _record_sse_metric("increment", "sse.connections_opened")
            except Exception as metrics_exc:  # noqa: BLE001 — metrics must never affect stream cleanup
                logger.debug(f"SSE metrics unavailable: {metrics_exc}")

            # Send SSE retry directive before any data events so the client
            # knows how long to wait before reconnecting on disconnect.
            yield f"retry: {retry_timeout}\n\n"

            queue: asyncio.Queue[Any] = asyncio.Queue()
            end_of_stream = object()

            async def _pump_events() -> None:
                try:
                    async for event in event_generator:
                        await queue.put(event)
                except BaseException as exc:  # noqa: BLE001 — surface producer failures through the stream
                    await queue.put(exc)
                finally:
                    await queue.put(end_of_stream)

            pump_task = asyncio.create_task(_pump_events())
            draft_withholder = LiveDraftWithholder()
            while True:
                elapsed = time.monotonic() - connection_start
                remaining = connection_timeout - elapsed
                if remaining <= 0:
                    logger.warning(
                        f"SSE connection timed out after {connection_timeout}s (root_call_id={last_root_call_id})",
                    )
                    error_event = create_error_event(
                        TimeoutError(f"SSE connection timed out after {connection_timeout}s"),
                        call_id=last_root_call_id,
                    )
                    if last_root_call_id:
                        error_event["root_call_id"] = last_root_call_id
                    error_event["seq"] = _next_terminal_seq()
                    yield _encode_sse_frame(error_event)
                    if not pump_task.done():
                        pump_task.cancel()
                        with contextlib.suppress(BaseException):
                            await pump_task
                    await _handle_stream_disconnect()
                    return

                wait_timeout = min(max(heartbeat_interval, 0.001), remaining)
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=wait_timeout)
                except timeout_error:
                    yield ": heartbeat\n\n"
                    continue

                if item is end_of_stream:
                    break
                if isinstance(item, BaseException):
                    raise item
                event = item

                # Handle Event objects
                if isinstance(event, Event):
                    # Track the root call_id so error events can be attributed
                    if event.root_call_id:
                        last_root_call_id = event.root_call_id
                    elif not event.parent_call_id and not last_root_call_id:
                        last_root_call_id = event.call_id

                    if event.seq is None:
                        raise ValueError(f"Event missing seq (call_id={event.call_id}, type={event.type.value})")

                    if not include_trace_phases and is_trace_phase_public_event(event):
                        _record_emitted_seq(event.seq)
                        continue

                    event_data = await draft_withholder.project(event_to_public_dict(event))
                    _record_emitted_seq(event.seq)

                    # Send as SSE data event
                    yield _encode_sse_frame(event_data)

                else:
                    # A plain payload is the complete wire frame, so it must not be
                    # depth-truncated; nested event content sits below several
                    # envelope levels (e.g. conversation stream snapshots/updates).
                    safe_event = safe_json_serialize(event, _max_depth=None)
                    if isinstance(safe_event, dict):
                        safe_event = dict(safe_event)
                        safe_event.setdefault("seq", seq)
                        _record_emitted_seq(safe_event.get("seq"))
                    seq += 1
                    yield _encode_sse_frame(safe_event)

        except cancelled_error:
            # Client disconnected — either cancel the backing call or only
            # detach from it, depending on how the stream was constructed.
            logger.debug(f"SSE stream cancelled (client disconnect, root_call_id={last_root_call_id})")
            _record_sse_metric("increment", "sse.disconnects", tags=["reason:cancelled"])
            # Release BEFORE re-raise: CancelledError propagation during task
            # teardown can prevent the finally block from executing. Swallow
            # any release failure so the primary CancelledError propagates —
            # a slot leak is recoverable; a masked cancel is not.
            try:
                _release_slot_once()
            except Exception as release_exc:  # noqa: BLE001
                logger.warning(f"SSE slot release failed during cancel: {release_exc}")
            await _handle_stream_disconnect()
            raise
        except GeneratorExit:
            logger.debug(f"SSE generator exit (client disconnect, root_call_id={last_root_call_id})")
            _record_sse_metric("increment", "sse.disconnects", tags=["reason:generator_exit"])
            # Release BEFORE re-raise: GeneratorExit during GC can skip finally.
            # Same swallow-on-release pattern: never mask GeneratorExit.
            try:
                _release_slot_once()
            except Exception as release_exc:  # noqa: BLE001
                logger.warning(f"SSE slot release failed during generator exit: {release_exc}")
            loop = _get_running_loop_or_none()
            if loop is not None:
                with contextlib.suppress(RuntimeError):
                    loop.create_task(_handle_stream_disconnect())
            raise
        except Exception as e:
            logger.error(f"Error in SSE event stream: {e}", exc_info=True)
            _record_sse_metric("increment", "sse.disconnects", tags=["reason:error"])

            # Send standardized error event using the tracked root call_id so the
            # frontend can match it to the active operation and clear loading state.
            # create_error_event classifies failures and controls unknown error wording.
            error_event = create_error_event(e, call_id=last_root_call_id)  # codeql[py/stack-trace-exposure]
            if last_root_call_id:
                error_event["root_call_id"] = last_root_call_id
            error_event["seq"] = _next_terminal_seq()
            yield _encode_sse_frame(error_event)
        finally:
            if pump_task is not None and not pump_task.done():
                pump_task.cancel()
                with contextlib.suppress(BaseException):
                    await pump_task
            _release_slot_once()
            _sse_duration = time.perf_counter() - _sse_start
            _record_sse_metric("histogram", "sse.duration_seconds", _sse_duration)
            _record_sse_metric("increment", "sse.connections_closed")

    # Return StreamingResponse with proper SSE configuration. Construction can
    # fail before ASGI receives the response, so keep lease cleanup in this
    # frame as well as in the stream and response call lifecycles.
    try:
        return _LeaseOwnedStreamingResponse(
            sse_event_stream(),
            sse_lease=sse_lease,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except BaseException:
        if sse_lease is not None:
            sse_lease.release()
        raise
