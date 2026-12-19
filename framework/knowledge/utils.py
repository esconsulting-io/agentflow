"""
Knowledge framework utilities for document type detection and configuration.
"""

from datetime import datetime, timezone
from pathlib import Path

# Centralized file extension to document type mapping
DOCUMENT_TYPE_MAPPING = {
    # Text files
    ".txt": "text",
    ".log": "text",
    ".csv": "csv",
    ".tsv": "csv",
    ".eml": "text",
    # Markdown files
    ".md": "markdown",
    ".markdown": "markdown",
    # Code files
    ".py": "code",
    ".js": "code",
    ".ts": "code",
    ".jsx": "code",
    ".tsx": "code",
    ".java": "code",
    ".cpp": "code",
    ".c": "code",
    ".h": "code",
    ".hpp": "code",
    ".cs": "code",
    ".php": "code",
    ".rb": "code",
    ".go": "code",
    ".rs": "code",
    ".swift": "code",
    ".kt": "code",
    ".scala": "code",
    ".r": "code",
    ".sql": "code",
    ".sh": "code",
    ".bash": "code",
    ".zsh": "code",
    ".fish": "code",
    # Web files
    ".html": "html",
    ".htm": "html",
    ".xml": "text",
    ".xhtml": "text",
    # Data files
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "text",
    ".ini": "text",
    ".cfg": "text",
    ".conf": "text",
    # Document files
    ".pdf": "pdf",
    ".docx": "docx",
    ".pptx": "powerpoint",
    ".xlsx": "excel",
    ".xls": "excel",
}


def get_document_type_from_extension(file_path: str) -> str:
    """
    Determine document type from file extension.

    Args:
        file_path: Path to the file or just the file extension

    Returns:
        Document type string (e.g., 'text', 'markdown', 'code', etc.)
        Defaults to 'text' for unknown extensions.
    """
    extension = file_path.lower() if file_path.startswith(".") else Path(file_path).suffix.lower()

    return DOCUMENT_TYPE_MAPPING.get(extension, "text")


def parse_chunk_timestamp(value: str) -> datetime:
    """Parse a stored chunk date (``modified_date`` / ``created_date``) as an aware datetime.

    Chunks store ISO 8601 strings. A value without a UTC offset, including a
    date-only value, is read as UTC. Anything else raises ``ValueError``.
    """
    if not isinstance(value, str):
        raise ValueError(f"Chunk timestamp must be an ISO 8601 string, got {type(value).__name__}: {value!r}")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed
