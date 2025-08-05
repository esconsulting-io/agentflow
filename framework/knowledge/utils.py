"""
Knowledge framework utilities for document type detection and configuration.
"""
from typing import Dict, Optional
from pathlib import Path


# Centralized file extension to document type mapping
DOCUMENT_TYPE_MAPPING = {
    # Text files
    '.txt': 'text',
    '.log': 'text',
    '.csv': 'text',
    
    # Markdown files
    '.md': 'markdown',
    '.markdown': 'markdown',
    
    # Code files
    '.py': 'code',
    '.js': 'code',
    '.ts': 'code',
    '.jsx': 'code',
    '.tsx': 'code',
    '.java': 'code',
    '.cpp': 'code',
    '.c': 'code',
    '.h': 'code',
    '.hpp': 'code',
    '.cs': 'code',
    '.php': 'code',
    '.rb': 'code',
    '.go': 'code',
    '.rs': 'code',
    '.swift': 'code',
    '.kt': 'code',
    '.scala': 'code',
    '.r': 'code',
    '.sql': 'code',
    '.sh': 'code',
    '.bash': 'code',
    '.zsh': 'code',
    '.fish': 'code',
    
    # Web files
    '.html': 'html',
    '.htm': 'html',
    '.xml': 'html',
    '.xhtml': 'html',
    
    # Data files
    '.json': 'json',
    '.yaml': 'yaml',
    '.yml': 'yaml',
    '.toml': 'text',
    '.ini': 'text',
    '.cfg': 'text',
    '.conf': 'text',
    
    # Document files
    '.pdf': 'pdf',
    '.docx': 'docx',
    '.doc': 'docx',
    '.rtf': 'text',
    '.odt': 'text',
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
    if file_path.startswith('.'):
        # Direct extension passed
        extension = file_path.lower()
    else:
        # Full path passed
        extension = Path(file_path).suffix.lower()
    
    return DOCUMENT_TYPE_MAPPING.get(extension, 'text')


def get_supported_extensions() -> Dict[str, str]:
    """
    Get all supported file extensions and their document types.
    
    Returns:
        Dictionary mapping file extensions to document types
    """
    return DOCUMENT_TYPE_MAPPING.copy()


def is_supported_extension(extension: str) -> bool:
    """
    Check if a file extension is supported.
    
    Args:
        extension: File extension (with or without leading dot)
        
    Returns:
        True if the extension is supported, False otherwise
    """
    if not extension.startswith('.'):
        extension = f'.{extension}'
    
    return extension.lower() in DOCUMENT_TYPE_MAPPING


def get_extensions_for_type(doc_type: str) -> list[str]:
    """
    Get all file extensions for a given document type.
    
    Args:
        doc_type: Document type (e.g., 'code', 'markdown')
        
    Returns:
        List of file extensions for that document type
    """
    return [ext for ext, dtype in DOCUMENT_TYPE_MAPPING.items() if dtype == doc_type] 