"""Shared artifact helpers for panel-style model deliberation tools."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from framework.artifacts.progress import ArtifactProgress, artifact_result_delta_payload
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService

PANEL_QUESTION_MAX_CHARS = 4000
PanelQuestion = Annotated[str, Field(max_length=PANEL_QUESTION_MAX_CHARS)]


def _require_panel_question(question: str, *, tool_name: str) -> str:
    if not isinstance(question, str) or not question.strip():
        raise ToolError("question is required.", tool_name=tool_name)
    return question.strip()


def _require_panel_int_bound(value: int, *, field_name: str, lo: int, hi: int, tool_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{field_name} must be an integer.", tool_name=tool_name)
    if value < lo or value > hi:
        raise ToolError(f"{field_name} must be between {lo} and {hi}.", tool_name=tool_name)
    return value


def _require_panel_deliberation_style(
    value: str,
    *,
    deliberation_styles: tuple[str, ...],
    tool_name: str,
) -> str:
    if not isinstance(value, str) or value not in deliberation_styles:
        allowed = ", ".join(deliberation_styles)
        raise ToolError(
            f"deliberation_style must be one of: {allowed}.",
            tool_name=tool_name,
            error_type="INVALID_DELIBERATION_STYLE",
        )
    return value


def model_panel_progress(
    artifact_type: str,
    artifact_id: str,
    phase: str,
    *,
    status_label: str,
) -> ArtifactProgress:
    """Build an ``ArtifactProgress`` delta that preserves the visible status line."""
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        phase=phase,
        status=status_label,
    )


def model_panel_result_delta(
    artifact_type: str,
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    conversation_id: str,
    artifact: Any | None = None,
) -> dict[str, Any]:
    """Build an artifact result delta for live cache synchronization."""
    return artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        conversation_id=conversation_id,
        content=content,
        state=state,
    )


async def update_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
) -> Any:
    artifact = await ArtifactService.update_artifact_content(
        artifact_id=artifact_id,
        content=content,
        updated_by_part_id=message_id,
    )
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while updating content")
    return artifact


async def complete_model_panel_artifact(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
) -> Any:
    """Persist a successful terminal artifact state or fail the tool."""
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="complete",
    )


async def mark_model_panel_state(
    artifact_id: str,
    content: dict[str, Any],
    message_id: str,
    *,
    stream_status: str,
) -> Any:
    """Persist terminal content and state or fail the tool."""
    await update_model_panel_artifact(artifact_id, content, message_id)
    artifact = await ArtifactService.update_artifact_state(
        artifact_id=artifact_id,
        state={"stream_status": stream_status},
    )
    if artifact is None:
        raise RuntimeError(f"Artifact {artifact_id} disappeared while marking it {stream_status}")
    return artifact
