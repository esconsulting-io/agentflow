"""Artifact catalog — DB-backed lifecycle registry."""

from framework.artifacts.catalog import (
    Artifact as Artifact,
    derive_status as derive_status,
    get_artifact as get_artifact,
    list_artifacts as list_artifacts,
)
from framework.artifacts.specs import artifact as artifact
