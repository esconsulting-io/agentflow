"""Canonical knowledge-base locators used by retrieval and citations."""

from __future__ import annotations

import re
from urllib.parse import quote, unquote_to_bytes

from agentflow_core.utils.validation import is_exact_str

_PERCENT_ESCAPE = re.compile(r"%(?:[0-9A-Fa-f]{2})")
_INVALID_LOCATOR_CHARACTERS = frozenset("\r\n\t")


def explicit_chunk_index(value: object) -> int | None:
    """Return a stored non-negative chunk index without inventing/coercing it."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def build_kb_chunk_locator(kb_id: object, chunk_id: object, chunk_index: object) -> str | None:
    """Return ``<kb_uuid>:<chunk_id>:<chunk_index>`` when all parts are valid."""
    if kb_id is None or chunk_id is None or chunk_index is None:
        return None
    kb_text = str(kb_id).strip()
    chunk_text = str(chunk_id).strip()
    if not kb_text or not chunk_text:
        return None
    index = explicit_chunk_index(chunk_index)
    if index is None:
        return None
    return f"{kb_text}:{chunk_text}:{index}"


def _strict_locator_segment(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not is_exact_str(value) or any(char.isspace() for char in value):
        raise ValueError(f"{field_name} must be a non-empty string without whitespace")
    if any(char in _INVALID_LOCATOR_CHARACTERS for char in value):
        raise ValueError(f"{field_name} contains an invalid control character")
    if field_name == "kb_id" and any(char in value for char in "/?#"):
        raise ValueError("kb_id cannot contain '/', '?' or '#'")
    return value


def build_kb_document_locator(kb_id: object, document_id: object) -> str:
    """Build a strict ``kb://`` locator with one encoded document segment."""
    kb_text = _strict_locator_segment(kb_id, field_name="kb_id")
    document_text = _strict_locator_segment(document_id, field_name="document_id")
    return f"kb://{quote(kb_text, safe='')}/{quote(document_text, safe='')}"


def _decode_locator_segment(value: str, *, field_name: str) -> str:
    has_invalid_escape = any(
        not _PERCENT_ESCAPE.fullmatch(value[index : index + 3]) for index, char in enumerate(value) if char == "%"
    )
    if not value or has_invalid_escape:
        raise ValueError(f"{field_name} must be percent-encoded")
    try:
        decoded = unquote_to_bytes(value).decode("utf-8")
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{field_name} is not valid UTF-8") from exc
    _strict_locator_segment(decoded, field_name=field_name)
    if quote(decoded, safe="") != value:
        raise ValueError(f"{field_name} must use its canonical percent encoding")
    return decoded


def parse_kb_document_locator(locator: object) -> tuple[str, str]:
    """Parse a strict ``kb://<kb_id>/<percent-encoded-document-id>`` locator."""
    if not isinstance(locator, str) or locator != locator.strip() or not locator.startswith("kb://"):
        raise ValueError("source must be a kb://<kb_id>/<document_id> URI")
    remainder = locator.removeprefix("kb://")
    kb_segment, separator, document_segment = remainder.partition("/")
    if not separator or not kb_segment or not document_segment or "/" in document_segment:
        raise ValueError("source must be a kb://<kb_id>/<document_id> URI")
    return (
        _decode_locator_segment(kb_segment, field_name="kb_id"),
        _decode_locator_segment(document_segment, field_name="document_id"),
    )
