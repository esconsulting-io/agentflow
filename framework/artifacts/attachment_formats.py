"""Per-artifact-type export-format mapping shared by save_as_file (the agent
tool) and context_writer (the framework summary writer).

Source-tag generation is centralized here so the upload endpoint allowlist
(``app/endpoints/attachments.py``) and the save_as_file tool stay in lockstep —
adding a new ``(artifact_type, fmt)`` pair lights up everywhere at once.
"""

from __future__ import annotations

HTML_ARTIFACT_TYPES = frozenset({"magazine", "html_canvas", "motion_html_canvas"})

ARTIFACT_FORMATS: dict[str, frozenset[str]] = {
    "report": frozenset({"docx", "pdf"}),
    **{t: frozenset({"html"}) for t in HTML_ARTIFACT_TYPES},
    "podcast_episode": frozenset({"mp3"}),
    "records_table": frozenset({"csv", "xlsx"}),
    "warehouse_query_result": frozenset({"csv", "xlsx"}),
}

CACHE_FORMATS: frozenset[str] = frozenset({"csv", "xlsx"})

# Canonical default format per artifact type, used when a caller references an
# artifact without specifying the output format (e.g. the draft_email auto-
# materializer that splices in ``file_id`` from a bare ``{art_id: ...}``).
# Every entry MUST be a member of ``ARTIFACT_FORMATS[type]`` — the assertion
# below guards against drift between this map and the legal-pair allowlist.
ARTIFACT_DEFAULT_FORMAT: dict[str, str] = {
    "report": "docx",
    "magazine": "html",
    "html_canvas": "html",
    "motion_html_canvas": "html",
    "podcast_episode": "mp3",
    "records_table": "xlsx",
    "warehouse_query_result": "xlsx",
}

for _type, _fmt in ARTIFACT_DEFAULT_FORMAT.items():
    _allowed = ARTIFACT_FORMATS.get(_type)
    if _allowed is None or _fmt not in _allowed:
        raise AssertionError(
            f"ARTIFACT_DEFAULT_FORMAT[{_type!r}] = {_fmt!r} is not in "
            f"ARTIFACT_FORMATS[{_type!r}] = {sorted(_allowed) if _allowed else None}; "
            "the default format must be a legal pair for save_as_file."
        )
del _type, _fmt, _allowed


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
