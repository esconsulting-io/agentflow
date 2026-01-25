"""
Formatting functions for prompt content.

This module provides functions for formatting documents and other content
for inclusion in prompts.
"""

from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


def format_documents(documents: list[dict[str, Any]], max_preview: int = 200) -> str:
    """
    Format document list for inclusion in prompts.
    
    Args:
        documents: List of document dicts with 'content' and optional 'source' keys.
        max_preview: Maximum length of content preview.
    
    Returns:
        Formatted documents string.
    """
    if not documents:
        return "<kb_content_empty>No relevant documents found.</kb_content_empty>"
    
    formatted = []
    for i, doc in enumerate(documents[:5], 1):
        content = doc.get("content", "")
        source = doc.get("source", "unknown")
        source_file = doc.get("source_file")
        chunk_index = doc.get("chunk_index")
        
        # Truncate content
        preview = content[:max_preview] + ("..." if len(content) > max_preview else "")
        
        # Build attributes
        attrs = f'index="{i}" source="{source}"'
        if source_file:
            safe_sf = str(source_file).replace('"', "'")
            attrs += f' source_file="{safe_sf}"'
        if chunk_index is not None:
            attrs += f' chunk_index="{chunk_index}"'
        
        formatted.append(f"<kb_document {attrs}>{preview}</kb_document>")
    
    return "\n".join(formatted)


def format_file_documents(file_contents: list[dict[str, Any]], max_preview: int = 200) -> str:
    """
    Format file attachments for inclusion in prompts.
    
    Args:
        file_contents: List of file content dicts with 'metadata' and 'content' keys.
        max_preview: Maximum length of content preview.
    
    Returns:
        Formatted file documents string.
    """
    if not file_contents:
        return "<file_content_empty>No files provided.</file_content_empty>"
    
    formatted = []
    for i, file_info in enumerate(file_contents, 1):
        metadata = file_info.get("metadata", {})
        content = file_info.get("content", {})
        
        filename = metadata.get("original_name", "unknown")
        file_id = metadata.get("file_id", "unknown")
        file_type = metadata.get("file_type", "unknown")
        processing = metadata.get("processing", False)
        
        if processing:
            text = metadata.get("summary", "Processing...")
        else:
            text = content.get("text", "")
        
        preview = text[:max_preview] + ("..." if len(text) > max_preview else "")
        
        formatted.append(
            f'<file_document index="{i}" filename="{filename}" uuid="{file_id}" type="{file_type}">'
            f"{preview}"
            f"</file_document>"
        )
    
    return "\n".join(formatted)


def format_file_attachments(file_contents: list[dict[str, Any]], text: str) -> str:
    """
    Backward-compatible wrapper used by vision fallback paths.

    Returns a single text string that includes the user's message plus a formatted
    representation of any file attachments.
    """
    files_block = format_file_documents(file_contents)
    if text:
        return f"{text}\n\n{files_block}"
    return files_block


def format_single_file_attachment(file_content: dict[str, Any], text: str) -> str:
    """Single-file convenience wrapper for `format_file_attachments`."""
    return format_file_attachments([file_content], text)


__all__ = [
    "format_documents",
    "format_file_documents",
    "format_file_attachments",
    "format_single_file_attachment",
]
