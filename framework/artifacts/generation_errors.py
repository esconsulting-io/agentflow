"""Server-owned recovery classification for rejected generated artifacts."""

from enum import Enum


class ArtifactRepairMode(Enum):
    PRIVATE = "private"
    DATA_RECOVERY = "data_recovery"


class AuthoredArtifactValidationError(ValueError):
    """Generated artifact inputs need correction by the author."""


class ArtifactDataRecoveryRequired(AuthoredArtifactValidationError):
    """A validated source needs re-querying before the requested artifact can be authored."""
