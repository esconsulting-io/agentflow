"""Typed state models for framework-shipped artifacts."""

from __future__ import annotations

from typing import Literal, TypeAlias

ArtifactStreamStatus: TypeAlias = Literal["in_progress", "executing", "complete", "error", "cancelled"]


__all__ = [
    "ArtifactStreamStatus",
]
