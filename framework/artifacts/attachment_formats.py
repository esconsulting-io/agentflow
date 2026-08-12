"""Artifact-owned export format policy shared by attachment consumers."""

from __future__ import annotations

from framework.artifacts.defaults import ArtifactExportFormat, get_artifact_default, load_artifact_defaults

CACHE_FORMATS: frozenset[str] = frozenset({"csv", "xlsx"})
WORKSPACE_FILE_SOURCE_TAG = "workspace_file"


def artifact_export_formats(artifact_type: str) -> frozenset[ArtifactExportFormat]:
    """Return the declared export formats for one artifact type."""
    default = get_artifact_default(artifact_type)
    return default.export_formats if default else frozenset()


def artifact_default_export_format(artifact_type: str) -> ArtifactExportFormat | None:
    """Return the declared default export format for one artifact type."""
    default = get_artifact_default(artifact_type)
    return default.default_export_format if default else None


def exportable_artifact_types() -> tuple[str, ...]:
    """Return every registered artifact type with an attachment export policy."""
    return tuple(sorted(default.name for default in load_artifact_defaults() if default.export_formats))


def artifact_source_tag(artifact_type: str, fmt: str) -> str:
    """Source tag persisted in attachment metadata for a materialized artifact."""
    return f"{artifact_type}_{fmt}"


def cache_source_tag(fmt: str) -> str:
    """Source tag for a cached query result materialized via save_as_file."""
    return f"cache_{fmt}"


def attachment_source_tags() -> frozenset[str]:
    """Return every source tag allowed for registered artifact/cache exports."""
    artifact_tags = {
        artifact_source_tag(default.name, fmt) for default in load_artifact_defaults() for fmt in default.export_formats
    }
    return (
        frozenset(artifact_tags)
        | frozenset(cache_source_tag(fmt) for fmt in CACHE_FORMATS)
        | frozenset({WORKSPACE_FILE_SOURCE_TAG})
    )


__all__ = [
    "CACHE_FORMATS",
    "artifact_default_export_format",
    "artifact_export_formats",
    "artifact_source_tag",
    "attachment_source_tags",
    "cache_source_tag",
    "exportable_artifact_types",
    "WORKSPACE_FILE_SOURCE_TAG",
]
