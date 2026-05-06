from pathlib import Path as PathLibPath
from typing import Any

_SOURCE_TYPE_FILE_TYPES = {
    "docx": "DOCX",
    "excel": "XLSX",
    "html": "HTML",
    "pdf": "PDF",
    "powerpoint": "PPTX",
    "url": "HTML",
    "website": "HTML",
}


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
    suffix = PathLibPath(filename).suffix.lstrip(".")
    if suffix:
        return suffix.upper()

    content_type = str(doc.get("content_type") or "").lower()
    if "html" in content_type:
        return "HTML"
    if "markdown" in content_type:
        return "MD"
    if content_type.startswith("text/"):
        return "TXT"

    source_type = str(doc.get("source_type") or default_source_type or "").lower()
    mapped_type = _SOURCE_TYPE_FILE_TYPES.get(source_type)
    if mapped_type:
        return mapped_type

    if source_type and source_type != "file":
        return source_type.upper()

    return "UNKNOWN"
