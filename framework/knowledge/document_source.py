"""Canonical knowledge-base document source classification."""

from __future__ import annotations

from typing import Any, Literal, TypedDict
from urllib.parse import urlparse

WEB_SOURCE_TYPES = frozenset({"html", "url", "website"})
FILE_SOURCE_TYPES = frozenset({"file", "pdf", "docx", "powerpoint", "excel"})


class KnowledgeBaseViewerLocator(TypedDict):
    source: Literal["knowledge_base"]
    kb_id: str
    document_id: str


def build_knowledge_base_viewer_locator(kb_id: str, document_id: str) -> KnowledgeBaseViewerLocator:
    """Build the canonical document-viewer locator payload."""
    return {
        "source": "knowledge_base",
        "kb_id": kb_id,
        "document_id": document_id,
    }


def _is_web_source_path(value: Any) -> bool:
    parsed = urlparse(str(value or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def resolve_document_source_type(
    doc: dict[str, Any],
    *,
    default_source_type: str | None = None,
) -> str | None:
    """Resolve one document's source type without applying a blanket KB default."""
    explicit_source_type = str(doc.get("source_type") or "").strip().lower()
    if explicit_source_type:
        return explicit_source_type

    default = str(default_source_type or "").strip().lower()
    source_path = doc.get("source_file") or doc.get("file_path")
    if default in WEB_SOURCE_TYPES and _is_web_source_path(source_path):
        return default
    return None


def document_viewer_is_addressable(
    doc: dict[str, Any],
    *,
    default_source_type: str | None = None,
) -> bool:
    """Return whether the exact document has a stored or reconstructable source."""
    return bool(str(doc.get("s3_key") or "").strip()) or (
        resolve_document_source_type(doc, default_source_type=default_source_type) in WEB_SOURCE_TYPES
    )
