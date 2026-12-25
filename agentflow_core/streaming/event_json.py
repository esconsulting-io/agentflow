"""Event-to-JSON projection for SSE and non-stream responses.

Converts ``Event`` objects to their base and public wire dicts and builds standardized error events.
"""

from datetime import datetime, timezone
import re
import time
from typing import Any

from agentflow_core.agent_chat_error_classifier import enrich_error_info, project_public_error_content
from agentflow_core.artifacts.child_drafts import withhold_artifact_drafts
from agentflow_core.artifacts.progress import ARTIFACT_RESULT_DELTA_CONTENT_TYPE, ArtifactResultDelta
from agentflow_core.context_usage import DEBUG_CAPTURE_METRIC_KEY, public_context_usage_from_metrics
from agentflow_core.models.events import USER_INTERACTION_EVENT_TYPES
from agentflow_core.models.executable import Event
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.kwargs_utils import build_call_id
from agentflow_core.utils.serialization import safe_json_serialize

logger = get_logger()


def event_to_base_dict(event: Event) -> dict[str, Any]:
    """
    Convert an Event to a JSON-ready dict (shared between SSE + non-stream collection).

    Intentionally excludes UI enrichment; use event_to_public_dict for the
    client-facing SSE/non-stream shape.
    """
    if event.timestamp is None:
        raise ValueError("Cannot serialize an event without a timestamp")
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
                # Include additional data (e.g., turn status metadata)
                **event.metadata.additional_data,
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


def event_to_public_dict(event: Event) -> dict[str, Any]:
    """Convert an Event to the enriched JSON shape used by both SSE and non-stream responses."""
    event_data = event_to_base_dict(event)
    error_content = event_data.get("content") if event_data["type"] == "error" else None
    if isinstance(error_content, dict):
        event_data["content"] = project_public_error_content(
            error_content, request_id=event.root_call_id or event.call_id
        )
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
        for field in ("content", "metadata"):
            event_data[field] = withhold_artifact_drafts(event_data.get(field), frozenset(), historical_snapshots=True)
    return event_data


def is_trace_phase_event(event: Event) -> bool:
    """Return true for internal trace-phase diagnostic events, which public streams hide by default."""
    return event.metadata is not None and event.metadata.additional_data.get("trace_phase") is True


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


def error_frame(*, call_id: str, content: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """Wrap error content that is already public in the stream's ``{"type": "error"}`` frame.

    ``create_error_event`` builds a frame from a live exception. Detached and replayed frames start from saved,
    redacted error info instead, so they use this envelope to keep one frame shape (ERR-2).
    """
    return {"type": "error", "call_id": call_id, **fields, "content": content}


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
    info = enrich_error_info(
        {
            "error_id": error_id,
            "error_message": redact_text(str(error), max_chars=500),
            "error_type": type(error).__name__,
        },
        exc=error,
        request_id=call_id or error_id,
    )
    return {
        "type": "error",
        "call_id": call_id or error_id,
        "content": project_public_error_content(info),
        # Keep ISO8601 as primary to match Event.timestamp; also include unix for debugging.
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "timestamp_unix": time.time(),
    }
