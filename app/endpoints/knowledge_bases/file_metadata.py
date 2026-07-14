from pathlib import Path as PathLibPath
from typing import Any
from urllib.parse import urlparse

_SOURCE_TYPE_FILE_TYPES = {
    "docx": "DOCX",
    "excel": "XLSX",
    "html": "HTML",
    "pdf": "PDF",
    "powerpoint": "PPTX",
    "url": "HTML",
    "website": "HTML",
}

_FILE_TYPE_MEDIA_TYPES = {
    "CSV": "text/csv",
    "DOCX": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "HTML": "text/html",
    "JSON": "application/json",
    "MD": "text/markdown",
    "PDF": "application/pdf",
    "PPTX": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "TXT": "text/plain",
    "XLSX": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
WEB_SOURCE_TYPES = frozenset({"html", "url", "website"})


def document_metadata_int(value: Any, *, allow_zero: bool = True) -> int | None:
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < (0 if allow_zero else 1):
        return None
    return number


def first_document_metadata_int(
    doc: dict[str, Any],
    *keys: str,
    allow_zero: bool = True,
) -> int | None:
    for key in keys:
        value = document_metadata_int(doc.get(key), allow_zero=allow_zero)
        if value is not None:
            return value
    return None


def get_document_filename(doc: dict[str, Any]) -> str:
    source_file = doc.get("source_file")
    if source_file:
        filename = PathLibPath(str(source_file)).name
        if filename:
            return filename
    return str(doc.get("document_id") or "")


def _is_web_source_path(value: Any) -> bool:
    parsed = urlparse(str(value or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def resolve_document_source_type(
    doc: dict[str, Any],
    *,
    default_source_type: str | None = None,
) -> str | None:
    """Resolve one document's source type without applying a blanket KB default.

    Explicit indexed document metadata is authoritative. A website/url KB default
    is allowed only when this exact document has an absolute HTTP(S) source path,
    so uploads in a mixed website KB remain file-backed unless their own metadata
    says otherwise.
    """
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
    """Return whether the exact document has a real S3 object or web reconstruction source."""
    return bool(str(doc.get("s3_key") or "").strip()) or (
        resolve_document_source_type(doc, default_source_type=default_source_type) in WEB_SOURCE_TYPES
    )


def resolve_document_size_bytes(doc: dict[str, Any], *, s3_size_bytes: int | None = None) -> int:
    if s3_size_bytes is not None:
        return max(int(s3_size_bytes), 0)

    size_bytes = first_document_metadata_int(
        doc,
        "metadata_file_size",
        "file_size",
        "indexed_size_bytes",
        "content_size_bytes",
        "content_length",
        allow_zero=False,
    )
    if size_bytes is not None:
        return size_bytes

    return 0


def derive_document_file_type(
    filename: str,
    doc: dict[str, Any],
    *,
    default_source_type: str | None = None,
) -> str:
    source_type = resolve_document_source_type(doc, default_source_type=default_source_type)
    mapped_type = _SOURCE_TYPE_FILE_TYPES.get(source_type or "")
    if mapped_type:
        return mapped_type

    content_type = str(doc.get("content_type") or "").lower()
    if "html" in content_type:
        return "HTML"
    if "markdown" in content_type:
        return "MD"
    if content_type.startswith("text/"):
        return "TXT"

    suffix = PathLibPath(filename).suffix.lstrip(".")
    if suffix:
        return suffix.upper()

    if source_type and source_type != "file":
        return source_type.upper()

    return "UNKNOWN"


def derive_document_media_type(
    filename: str,
    doc: dict[str, Any],
    *,
    default_source_type: str | None = None,
) -> str:
    explicit_media_type = str(doc.get("media_type") or "").strip().lower()
    if explicit_media_type:
        return explicit_media_type.split(";", 1)[0].strip()

    source_type = resolve_document_source_type(doc, default_source_type=default_source_type)
    if source_type in WEB_SOURCE_TYPES:
        return "text/html"

    content_type = str(doc.get("content_type") or "").strip().lower()
    if content_type:
        return content_type.split(";", 1)[0].strip()

    file_type = derive_document_file_type(filename, doc, default_source_type=default_source_type)
    return _FILE_TYPE_MEDIA_TYPES.get(file_type, "application/octet-stream")


def derive_document_viewer_media_type(
    filename: str,
    doc: dict[str, Any],
    *,
    default_source_type: str | None = None,
) -> str:
    """Media type emitted by the canonical viewer for one exact document."""
    source_type = resolve_document_source_type(doc, default_source_type=default_source_type)
    if not str(doc.get("s3_key") or "").strip() and source_type in WEB_SOURCE_TYPES:
        return "text/plain"
    return derive_document_media_type(filename, doc, default_source_type=default_source_type)
