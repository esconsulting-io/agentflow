"""Artifact type-name contract shared by artifact specs and the resources that require them."""

from __future__ import annotations

import re

# Snake-case, matching ``app/endpoints/artifact_types.py``.
# Artifact names double as XML tag names the LLM emits (``<my_type>...``)
# and as keys for the Python summarizer registry — underscores keep both
# uses clean; hyphens would force tag quoting + block Python identifier pairing.


APPROVAL_ARTIFACT_TYPE = "approval_request"


INTERNAL_ARTIFACT_TYPES = frozenset({APPROVAL_ARTIFACT_TYPE})


ARTIFACT_TYPE_PATTERN = re.compile(r"^[a-z_][a-z0-9_]*$")
ARTIFACT_TYPE_MAX_LENGTH = 64


def validate_required_artifact_types(value: object, *, owner_label: str) -> list[str]:
    """Validate an ordered list of distinct exact artifact type names a resource requires."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{owner_label} required_artifacts must be a list")
    validated: list[str] = []
    for artifact_type in value:
        if not isinstance(artifact_type, str) or not ARTIFACT_TYPE_PATTERN.fullmatch(artifact_type):
            raise ValueError(
                f"{owner_label} required artifact {artifact_type!r} must match {ARTIFACT_TYPE_PATTERN.pattern}"
            )
        if len(artifact_type) > ARTIFACT_TYPE_MAX_LENGTH:
            raise ValueError(
                f"{owner_label} required artifact {artifact_type!r} exceeds {ARTIFACT_TYPE_MAX_LENGTH} chars"
            )
        if artifact_type in validated:
            raise ValueError(f"{owner_label} has duplicate required artifact {artifact_type!r}")
        validated.append(artifact_type)
    return validated


APPROVAL_ARTIFACT_TYPE = "approval_request"
INTERNAL_ARTIFACT_TYPES = frozenset({APPROVAL_ARTIFACT_TYPE})
