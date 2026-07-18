"""Explicit final-result contract for tools that produce durable artifacts."""

from typing import Any, Literal, TypedDict, TypeGuard

ARTIFACT_OUTPUT_KIND = "artifact_output"


class ArtifactOutput(TypedDict):
    """A tool result that the runtime must present once at the producing scope."""

    kind: Literal["artifact_output"]
    artifact_id: str
    artifact_type: str


def is_artifact_output(value: Any) -> TypeGuard[ArtifactOutput]:
    """Return whether a serialized tool result satisfies the exact ArtifactOutput contract."""
    return (
        isinstance(value, dict)
        and value.get("kind") == ARTIFACT_OUTPUT_KIND
        and isinstance(value.get("artifact_id"), str)
        and bool(value["artifact_id"])
        and value["artifact_id"].strip() == value["artifact_id"]
        and isinstance(value.get("artifact_type"), str)
        and bool(value["artifact_type"])
        and value["artifact_type"].strip() == value["artifact_type"]
    )
