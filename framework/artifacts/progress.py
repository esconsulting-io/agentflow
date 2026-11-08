"""Shared helpers for artifact-scoped live progress."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from framework.artifacts.defaults import ArtifactDefault, ProgressPhrase, get_artifact_default
from framework.artifacts.json_contract import canonical_json_hash
from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.artifacts.specs import ARTIFACT_TYPE_MAX_LENGTH, ARTIFACT_TYPE_PATTERN
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.datetime_utils import iso_or_none

logger = get_logger()
_TRUNCATION_MARKER = "\n\n[truncated]"
MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT = len(_TRUNCATION_MARKER)
ARTIFACT_PROGRESS_CONTENT_TYPE = "artifact_progress"
ARTIFACT_RESULT_DELTA_CONTENT_TYPE = "artifact_result_delta"
# Stands in for a sub-agent's unpublished draft on every user-visible channel.
ARTIFACT_DRAFT_CONTENT_TYPE = "artifact_draft"


class _ArtifactLivePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ArtifactProgress(_ArtifactLivePayload):
    """Structured progress payload for updating durable artifact state.

    This does not present the artifact. A tool's ordinary terminal result
    returns ``artifact_ids`` for the agent to consider presenting.
    """

    type: Literal["artifact_progress"] = ARTIFACT_PROGRESS_CONTENT_TYPE
    artifact_id: str = Field(pattern=ARTIFACT_ID_PATTERN.pattern)
    artifact_type: str = Field(pattern=ARTIFACT_TYPE_PATTERN.pattern, max_length=ARTIFACT_TYPE_MAX_LENGTH)
    phase: str
    status: str | None = None


class ArtifactResultDelta(_ArtifactLivePayload):
    """Full replacement content snapshot, including partial generation snapshots."""

    type: Literal["artifact_result_delta"] = ARTIFACT_RESULT_DELTA_CONTENT_TYPE
    artifact_id: str = Field(pattern=ARTIFACT_ID_PATTERN.pattern)
    artifact_type: str = Field(pattern=ARTIFACT_TYPE_PATTERN.pattern, max_length=ARTIFACT_TYPE_MAX_LENGTH)
    conversation_id: str = Field(min_length=1)
    content: dict[str, Any]
    content_hash: str | None = Field(
        default=None,
        strict=True,
        pattern=r"^[0-9a-f]{64}$",
        description="Canonical SHA-256 of this content snapshot; absent on older stored events.",
    )
    state: dict[str, Any] | None = None
    preview: dict[str, Any] | None = None
    created_by_part_id: str | None = None
    updated_by_part_id: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class ArtifactProgressContractError(ToolError):
    """Raised when a tool-owned artifact progress sequence is missing or malformed."""

    def __init__(self, message: str, *, tool_name: str | None = None):
        super().__init__(
            message,
            tool_name=tool_name,
            is_retryable=False,
            error_type="ARTIFACT_PROGRESS_CONTRACT_ERROR",
        )


def _missing_artifact_progress_contract(name: str, *, owner_label: str) -> ArtifactProgressContractError:
    return ArtifactProgressContractError(
        f"Artifact type {name!r} must declare stream_progress and progress_updates.",
        tool_name=owner_label,
    )


def _resolve_artifact_default(
    name: str | None = None,
    artifact_default: ArtifactDefault | None = None,
) -> ArtifactDefault | None:
    if artifact_default is not None:
        return artifact_default
    if not name:
        return None
    return get_artifact_default(name)


def artifact_uses_progress_stream(
    name: str | None = None,
    *,
    artifact_default: ArtifactDefault | None = None,
) -> bool:
    """Return True when an artifact type declares reusable progress copy."""
    resolved = _resolve_artifact_default(name, artifact_default)
    return bool(resolved and resolved.stream_progress and resolved.progress_updates)


def artifact_progress_update(
    name: str | None = None,
    *,
    index: int = 0,
    artifact_default: ArtifactDefault | None = None,
) -> ProgressPhrase | None:
    """Return a clamped progress update from an artifact's default metadata."""
    resolved = _resolve_artifact_default(name, artifact_default)
    if resolved is None or not artifact_uses_progress_stream(artifact_default=resolved):
        return None
    safe_index = max(0, min(index, len(resolved.progress_updates) - 1))
    return resolved.progress_updates[safe_index]


def artifact_progress_state(
    name: str | None = None,
    *,
    index: int = 0,
    artifact_default: ArtifactDefault | None = None,
) -> dict[str, str]:
    """Return artifact state fields consumed by registered artifact renderers."""
    update = artifact_progress_update(name, index=index, artifact_default=artifact_default)
    if update is None:
        return {}
    return {
        "progress_phase": update.phase,
        "status_label": update.status,
    }


def artifact_progress_payload(
    artifact_id: str,
    name: str | None = None,
    *,
    index: int = 0,
    artifact_default: ArtifactDefault | None = None,
) -> dict[str, Any] | None:
    """Build an ``ArtifactProgress`` live-delta payload from artifact defaults."""
    resolved = _resolve_artifact_default(name, artifact_default)
    state = artifact_progress_state(name, index=index, artifact_default=resolved)
    if not resolved or not state:
        return None
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=name or resolved.name,
        phase=state["progress_phase"],
        status=state["status_label"],
    ).model_dump(exclude_none=True)


def _progress_update_from_sequence(
    progress_updates: Sequence[ProgressPhrase],
    *,
    index: int,
    owner_label: str,
) -> ProgressPhrase:
    if not progress_updates:
        raise ArtifactProgressContractError(
            f"{owner_label} must declare progress_updates.",
            tool_name=owner_label,
        )
    if index < 0:
        raise ArtifactProgressContractError(
            f"{owner_label} progress index {index} is negative; progress indexes must be zero or greater.",
            tool_name=owner_label,
        )
    if index >= len(progress_updates):
        raise ArtifactProgressContractError(
            f"{owner_label} progress index {index} is outside the declared progress_updates range "
            f"0..{len(progress_updates) - 1}.",
            tool_name=owner_label,
        )
    update = progress_updates[index]
    if not isinstance(update, ProgressPhrase):
        raise ArtifactProgressContractError(
            f"{owner_label} progress_updates entries must be ProgressPhrase instances.",
            tool_name=owner_label,
        )
    return update


def artifact_progress_state_from_updates(
    progress_updates: Sequence[ProgressPhrase],
    *,
    index: int = 0,
    owner_label: str = "Artifact producer",
) -> dict[str, str]:
    """Return UI state fields from an explicit tool-owned progress sequence."""
    update = _progress_update_from_sequence(progress_updates, index=index, owner_label=owner_label)
    return {
        "progress_phase": update.phase,
        "status_label": update.status,
    }


def artifact_progress_payload_from_updates(
    artifact_id: str,
    artifact_type: str,
    progress_updates: Sequence[ProgressPhrase],
    *,
    index: int = 0,
    owner_label: str = "Artifact producer",
) -> dict[str, Any]:
    """Build an ``ArtifactProgress`` payload from an explicit tool-owned progress sequence."""
    state = artifact_progress_state_from_updates(progress_updates, index=index, owner_label=owner_label)
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        phase=state["progress_phase"],
        status=state["status_label"],
    ).model_dump(exclude_none=True)


def require_artifact_progress_state(
    name: str,
    *,
    index: int,
    progress_updates: Sequence[ProgressPhrase] | None = None,
    owner_label: str = "Artifact producer",
) -> dict[str, str]:
    """Return artifact progress state, requiring registered artifact progress metadata."""
    if progress_updates is not None:
        return artifact_progress_state_from_updates(progress_updates, index=index, owner_label=owner_label)
    resolved = _resolve_artifact_default(name)
    if not artifact_uses_progress_stream(artifact_default=resolved):
        raise _missing_artifact_progress_contract(name, owner_label=owner_label)
    assert resolved is not None
    return artifact_progress_state_from_updates(resolved.progress_updates, index=index, owner_label=owner_label)


def require_artifact_progress_payload(
    artifact_id: str,
    name: str,
    *,
    index: int,
    progress_updates: Sequence[ProgressPhrase] | None = None,
    owner_label: str = "Artifact producer",
) -> dict[str, Any]:
    """Build an artifact progress payload, requiring registered artifact progress metadata."""
    if progress_updates is not None:
        return artifact_progress_payload_from_updates(
            artifact_id,
            name,
            progress_updates,
            index=index,
            owner_label=owner_label,
        )
    resolved = _resolve_artifact_default(name)
    if not artifact_uses_progress_stream(artifact_default=resolved):
        raise _missing_artifact_progress_contract(name, owner_label=owner_label)
    assert resolved is not None
    return artifact_progress_payload_from_updates(
        artifact_id,
        name,
        resolved.progress_updates,
        index=index,
        owner_label=owner_label,
    )


async def advance_artifact_progress(
    artifact_id: str,
    name: str,
    index: int,
    progress_updates: Sequence[ProgressPhrase] | None = None,
    owner_label: str = "Artifact producer",
) -> dict[str, Any]:
    """Persist and emit the next artifact progress state."""
    from framework.services.artifact_service import ArtifactService

    state_update = {
        "stream_status": "executing",
        **require_artifact_progress_state(
            name,
            index=index,
            progress_updates=progress_updates,
            owner_label=owner_label,
        ),
    }
    artifact = await ArtifactService.update_artifact_state(artifact_id, state_update)
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while advancing progress")
    return require_artifact_progress_payload(
        artifact_id,
        name,
        index=index,
        progress_updates=progress_updates,
        owner_label=owner_label,
    )


async def mark_artifact_cancelled(artifact_id: str) -> None:
    """Persist the shared cancelled state for streaming artifact tools."""
    from framework.services.artifact_service import ArtifactService

    await ArtifactService.update_artifact_state(
        artifact_id,
        {"stream_status": "cancelled", "status_label": "Cancelled", "progress_phase": None},
    )


def truncate_artifact_text(value: str | None, limit: int) -> str:
    """Strip and truncate optional artifact helper text.

    ``None`` means the optional text was omitted. Other non-string values are
    caller contract bugs and raise instead of silently becoming blank context.
    This intentionally tightens the old per-tool helpers: canvas and podcast
    tools pass typed ``str | None`` fields, so repairing malformed values here
    would hide the upstream contract violation. ``limit`` is the returned
    string cap, including the truncation marker when one is appended.
    """
    validate_artifact_text_limit(limit, owner_label="artifact helper text")
    if value is None:
        return ""
    if not isinstance(value, str):
        # This helper is intentionally strict: malformed tool-owned text should
        # be rejected at the contract boundary instead of repaired into silence.
        raise ArtifactProgressContractError("artifact helper text must be a string or None.")
    text = value.strip()
    if len(text) <= limit:
        return text
    return text[: limit - MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT] + _TRUNCATION_MARKER


def validate_artifact_text_limit(limit: int, *, owner_label: str) -> None:
    if limit < MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT:
        raise ArtifactProgressContractError(
            f"{owner_label} limit {limit} must fit the truncation marker length {MIN_TRUNCATED_ARTIFACT_TEXT_LIMIT}."
        )


def _artifact_string_attr(artifact: Any | None, name: str) -> str | None:
    value = getattr(artifact, name, None)
    return value if isinstance(value, str) else None


def _artifact_state(artifact: Any | None) -> dict[str, Any]:
    value = getattr(artifact, "state", None)
    return value if isinstance(value, dict) else {}


def artifact_result_delta_payload(
    *,
    artifact_id: str,
    artifact_type: str,
    conversation_id: str,
    content: dict[str, Any],
    state: dict[str, Any] | None = None,
    artifact: Any | None = None,
) -> dict[str, Any]:
    """Build an ``ArtifactResultDelta`` snapshot for live cache synchronization."""
    merged_state = {
        **_artifact_state(artifact),
        **(state or {}),
    }
    preview = None
    try:
        from framework.artifacts.preview import compute_artifact_preview

        preview = compute_artifact_preview(artifact_type, content)
    except (ImportError, TypeError, ValueError) as e:
        logger.warning(
            "Failed to compute artifact live preview",
            event="artifact.result_delta_preview_failed",
            data={
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "error": str(e)[:240],
            },
        )
        preview = None

    return ArtifactResultDelta(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=conversation_id,
        content=content,
        content_hash=canonical_json_hash(content),
        state=merged_state or None,
        preview=preview,
        created_by_part_id=_artifact_string_attr(artifact, "created_by_part_id"),
        updated_by_part_id=_artifact_string_attr(artifact, "updated_by_part_id"),
        created_at=iso_or_none(getattr(artifact, "created_at", None)),
        updated_at=iso_or_none(getattr(artifact, "updated_at", None)),
    ).model_dump(exclude_none=True)


def terminal_artifact_state(name: str, stream_status: str) -> dict[str, Any]:
    """Build the persisted ``state`` patch for an artifact's terminal status.

    Pure function of ``name`` + ``stream_status`` (no middleware
    instance state), so the reflection-reject supersede path can reuse the
    exact patch the streaming finalize/rescue paths write.
    """
    state: dict[str, Any] = {"stream_status": stream_status}
    if stream_status in {"complete", "error", "cancelled"} and artifact_uses_progress_stream(
        name,
        artifact_default=get_artifact_default(name),
    ):
        state.update({"status_label": None, "progress_phase": None})
    return state
