"""Validate stored knowledge source keys independently of the storage client."""

from __future__ import annotations


class InvalidKBSourceObjectKeyError(ValueError):
    """Raised when a persisted key uses a fabricated URL/path shape that must never be stored."""


def validate_kb_source_object_key(value: str | None, *, kb_id: str) -> str:
    """Require the exact non-empty, trimmed S3 key persisted with every document.

    Rejects pre-#787 fabricated shapes that were string-synthesized without upload:
    URL-embedded keys (``knowledge_bases/{kb}/https://…``), empty path segments
    (``…//{path}``), and absolute filesystem path leaks (``/app/uploads/…``).
    """
    if not isinstance(kb_id, str) or not kb_id or kb_id != kb_id.strip() or "/" in kb_id:
        raise ValueError("KB id must be a non-empty, trimmed path segment")
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("KB source object key must be a non-empty, trimmed string")
    if "://" in value:
        raise InvalidKBSourceObjectKeyError("KB source object key must not embed a URL (upload returned keys only)")
    if "//" in value:
        raise InvalidKBSourceObjectKeyError("KB source object key must not contain empty path segments")
    if value.startswith("/") or "/app/uploads/" in value:
        raise InvalidKBSourceObjectKeyError("KB source object key must not embed a filesystem path")
    segments = value.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise InvalidKBSourceObjectKeyError(
            "KB source object key must not contain empty, current, or parent directory segments"
        )
    if segments[:2] != ["knowledge_bases", kb_id] or len(segments) < 3:
        raise InvalidKBSourceObjectKeyError(f"KB source object key must belong to knowledge_bases/{kb_id}/")
    if len(segments) >= 3 and segments[0] == "knowledge_bases":
        remainder = "/".join(segments[2:])
        if remainder.startswith(("Users/", "home/", "private/", "var/", "tmp/")):
            raise InvalidKBSourceObjectKeyError("KB source object key must not embed a filesystem path")
    return value
