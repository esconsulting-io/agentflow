"""Per-artifact-type export-format mapping shared by save_as_file (the agent
tool) and context_writer (the framework summary writer).

Source-tag generation is centralized here so the upload endpoint allowlist
(``app/endpoints/attachments.py``) and the save_as_file tool stay in lockstep —
adding a new ``(artifact_type, fmt)`` pair lights up everywhere at once.
"""

from __future__ import annotations

_HTML_ARTIFACT_TYPES = frozenset({"magazine", "html_canvas", "motion_html_canvas"})

ARTIFACT_FORMATS: dict[str, frozenset[str]] = {
    "report": frozenset({"docx", "pdf"}),
    **{t: frozenset({"html"}) for t in _HTML_ARTIFACT_TYPES},
    "podcast_episode": frozenset({"mp3"}),
    "records_table": frozenset({"csv", "xlsx"}),
    "warehouse_query_result": frozenset({"csv", "xlsx"}),
}

CACHE_FORMATS: frozenset[str] = frozenset({"csv", "xlsx"})


def artifact_source_tag(artifact_type: str, fmt: str) -> str:
    """Source tag persisted in attachment metadata for a materialized artifact."""
    return f"{artifact_type}_{fmt}"


def cache_source_tag(fmt: str) -> str:
    """Source tag for a cached query result materialized via save_as_file."""
    return f"cache_{fmt}"


# Every (artifact_type, fmt) and (cache, fmt) pairing the save_as_file tool
# is allowed to produce. The /attachments upload endpoint allowlist generates
# from this so a new pair lights up everywhere at once.
ATTACHMENT_SOURCE_TAGS: frozenset[str] = frozenset(
    artifact_source_tag(type_, fmt) for type_, fmts in ARTIFACT_FORMATS.items() for fmt in fmts
) | frozenset(cache_source_tag(fmt) for fmt in CACHE_FORMATS)
