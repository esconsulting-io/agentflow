from pathlib import Path as PathLibPath

from agentflow_core.citations.document_source import (
    WEB_SOURCE_TYPES,
    resolve_document_source_type,
)
from agentflow_core.utils.json_types import JsonObject

_SOURCE_TYPE_FILE_TYPES = {
    "docx": "DOCX",
    "excel": "XLSX",
    "html": "HTML",
    "pdf": "PDF",
    "powerpoint": "PPTX",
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


def derive_document_file_type(
    filename: str,
    doc: JsonObject,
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
    doc: JsonObject,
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
    doc: JsonObject,
    *,
    default_source_type: str | None = None,
) -> str:
    """Media type emitted by the canonical viewer for one exact document."""
    source_type = resolve_document_source_type(doc, default_source_type=default_source_type)
    if not str(doc.get("s3_key") or "").strip() and source_type in WEB_SOURCE_TYPES:
        return "text/plain"
    return derive_document_media_type(filename, doc, default_source_type=default_source_type)
