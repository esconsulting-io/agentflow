"""Authoring errors for model-written artifacts and the one message that reports them."""

from agentflow_core.artifacts.specs import ArtifactContentValidationError


class ArtifactFinalizationError(RuntimeError):
    """Raised when an in-flight artifact cannot be finalized for its active row."""


class AuthoredArtifactValidationError(ValueError):
    """Generated artifact inputs need correction by the author."""


def artifact_content_error_message(error: ValueError | str) -> str:
    """The validation error an author receives, whether it wrote the artifact inline or through a tool."""
    issues = error.feedback if isinstance(error, ArtifactContentValidationError) else str(error)
    return f"Artifact content is invalid. Fields to correct:\n{issues}"
