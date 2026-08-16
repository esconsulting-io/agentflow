"""
Knowledge framework utilities for document type detection and configuration.
"""

from pathlib import Path

# Centralized file extension to document type mapping
DOCUMENT_TYPE_MAPPING = {
    # Text files
    ".txt": "text",
    ".log": "text",
    ".csv": "csv",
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
    ".xml": "html",
    ".xhtml": "html",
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
    ".rtf": "text",
    ".odt": "text",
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
