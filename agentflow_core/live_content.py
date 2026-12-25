"""Live content types shared by tool execution, event recording and timeline rendering."""

from typing import Any

from agentflow_core.artifacts.progress import (
    ARTIFACT_DRAFT_CONTENT_TYPE as _ARTIFACT_DRAFT_CONTENT_TYPE,
    ARTIFACT_PROGRESS_CONTENT_TYPE as _ARTIFACT_PROGRESS_CONTENT_TYPE,
    ARTIFACT_RESULT_DELTA_CONTENT_TYPE as _ARTIFACT_RESULT_DELTA_CONTENT_TYPE,
    ArtifactProgress as _ArtifactProgress,
    ArtifactResultDelta as _ArtifactResultDelta,
)
from agentflow_core.artifacts.result_preview import is_private_artifact_read_result
from agentflow_core.artifacts.view_models import ArtifactViewCommand

STRUCTURED_PREVIEW_CONTENT_TYPE = "structured_preview"
TOOL_PROGRESS_CONTENT_TYPE = "tool_progress"
TOOL_RESULT_DELTA_CONTENT_TYPE = "tool_result_delta"
LIVE_STREAM_CONTENT_TYPES = frozenset(
    {
        "artifact_view_command",
        STRUCTURED_PREVIEW_CONTENT_TYPE,
        TOOL_PROGRESS_CONTENT_TYPE,
        TOOL_RESULT_DELTA_CONTENT_TYPE,
        _ARTIFACT_PROGRESS_CONTENT_TYPE,
        _ARTIFACT_RESULT_DELTA_CONTENT_TYPE,
        _ARTIFACT_DRAFT_CONTENT_TYPE,
    }
)


def _payload_type(payload: Any) -> str | None:
    payload_type = payload.get("type") if isinstance(payload, dict) else getattr(payload, "type", None)
    return payload_type if isinstance(payload_type, str) else None


def get_live_stream_content_type(payload: Any) -> str | None:
    """Return the exact live stream content type for a supported payload."""
    if is_private_artifact_read_result(payload):
        return None
    payload_type = _payload_type(payload)
    return payload_type if payload_type in LIVE_STREAM_CONTENT_TYPES else None


def validate_live_stream_content_type(payload: Any) -> str | None:
    """Validate a newly emitted live payload and return its content type."""
    payload_type = get_live_stream_content_type(payload)
    if payload_type == "artifact_view_command":
        ArtifactViewCommand.model_validate(payload)
    elif payload_type == _ARTIFACT_PROGRESS_CONTENT_TYPE:
        _ArtifactProgress.model_validate(payload)
    elif payload_type == _ARTIFACT_RESULT_DELTA_CONTENT_TYPE:
        _ArtifactResultDelta.model_validate(payload)
    return payload_type


def is_live_stream_content_type(content_type: Any) -> bool:
    """Return True when ``content_type`` is one of the live stream channels."""
    return isinstance(content_type, str) and content_type in LIVE_STREAM_CONTENT_TYPES
