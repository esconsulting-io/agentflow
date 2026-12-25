"""Validate virtual Wiki paths without initializing the Wiki write service."""

from __future__ import annotations

MAX_WIKI_PATH_CHARS = 500


def _validate_virtual_path(value: object, *, require_markdown: bool) -> str:
    if not isinstance(value, str):
        raise ValueError("path must be a string")
    if not value:
        raise ValueError("path is required")
    if value != value.strip():
        raise ValueError("path cannot include leading or trailing whitespace")
    if len(value) > MAX_WIKI_PATH_CHARS:
        raise ValueError(f"path cannot exceed {MAX_WIKI_PATH_CHARS} characters")
    if value.startswith("/"):
        raise ValueError("path must be relative to the wiki root")
    if "\\" in value:
        raise ValueError("path must use '/' separators")
    if any(char.isspace() for char in value):
        raise ValueError("path cannot contain whitespace")
    if "\x00" in value:
        raise ValueError("path cannot contain NUL")
    parts = value.split("/")
    for index, segment in enumerate(parts):
        if segment in {"", ".", ".."}:
            raise ValueError("path cannot contain empty, '.', or '..' segments")
        if segment.startswith("."):
            raise ValueError("path cannot contain hidden segments")
        if index < len(parts) - 1 and segment.endswith(".md"):
            raise ValueError("path directories cannot end with .md")
    if require_markdown and not value.endswith(".md"):
        raise ValueError("wiki page paths must end with .md")
    return value


def validate_wiki_page_path(path: object) -> str:
    """Validate a markdown page path relative to the wiki root."""
    return _validate_virtual_path(path, require_markdown=True)
