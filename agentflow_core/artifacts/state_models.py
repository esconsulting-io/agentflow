"""Typed state models for framework-shipped artifacts."""

from __future__ import annotations

from typing import Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field

ArtifactStreamStatus: TypeAlias = Literal["in_progress", "executing", "complete", "error", "cancelled"]


class ArtifactDraftState(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_status: ArtifactStreamStatus | None = None
    display_mode: Literal["inline", "panel"] | None = Field(default=None, exclude_if=lambda value: value is None)


__all__ = [
    "ArtifactDraftState",
    "ArtifactStreamStatus",
]
