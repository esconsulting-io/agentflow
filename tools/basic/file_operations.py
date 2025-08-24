"""File operation tools for reading, writing, and listing files."""

import asyncio
import glob
import os
import re
from pathlib import Path
import logging

from framework.decorators import tool
from typing import Literal
from framework.attachments import get_attachment_content
from framework.services import ServiceRegistry

# Setup logger for this module
logger = logging.getLogger(__name__)

# UUID pattern for detecting query result file UUIDs
UUID_PATTERN = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.IGNORECASE)
QUERY_RESULTS_DIR = "uploads/query_results"


@tool(
    agent="MasterAgent",
    name="read_file",
    description="Read file contents using UUID or file path. IMPORTANT: For uploaded attachments, use the UUID (shown in document headers like 'UUID: abc-123-def'), NOT the filename. Also supports SQL query result UUIDs.",
    tags=["file", "filesystem", "read", "uuid", "attachment"],
    group="File Operations",
    icon="document-text"
)
async def read_file(path: str, max_lines: int = 0) -> str:
    """Read a file from disk using UUID or file path.
    
    IMPORTANT: For uploaded attachments, always use the UUID identifier, not the filename.
    The UUID is shown in document headers like "Document 1: filename.txt (UUID: abc-123-def)".
    
    Args:
        path: UUID of uploaded attachment OR file path OR UUID of saved SQL query result
        max_lines: Maximum number of lines to read (0 means read entire file)
        
    Returns:
        File contents as string
        
    Examples:
        # Uploaded attachment UUID (PREFERRED for attachments)
        read_file("b2ecd2c6-3039-4110-bf52-b623a8bf8bd4")
        
        # Regular file path
        read_file("/path/to/file.txt")
        
        # SQL query result UUID
        read_file("550e8400-e29b-41d4-a716-446655440000")
    """
    try:
        # Check if path looks like a UUID 
        if UUID_PATTERN.match(path):
            # This is a UUID - check for uploaded attachments first
            try:
                file_content = await get_attachment_content(path)
                if file_content:
                    # Found attachment - return formatted content
                    metadata = file_content['metadata']
                    content = file_content['content']
                    
                    result_parts = [
                        f"**Uploaded File:** {metadata['original_name']} ({metadata['file_type']})",
                        f"**Size:** {metadata['file_size']:,} bytes",
                        f"**Uploaded:** {metadata['uploaded_at'][:19].replace('T', ' ')}",
                        f"**Summary:** {content['summary']}",
                        "",
                        "**Content:**",
                        content['text']
                    ]
                    
                    full_content = "\n".join(result_parts)
                    
                    # Apply max_lines limit if specified
                    if max_lines > 0:
                        lines = full_content.split('\n')
                        if len(lines) > max_lines:
                            limited_lines = lines[:max_lines]
                            limited_lines.append(f"... [truncated, showing first {max_lines} lines] ...")
                            full_content = '\n'.join(limited_lines)
                    
                    logger.info(f"Read uploaded attachment: {metadata['original_name']} (ID: {path})")
                    return full_content
            except Exception as e:
                logger.debug(f"Not an attachment UUID or error reading attachment {path}: {e}")
            
            # Not an attachment - try SQL query results
            query_results_path = Path(QUERY_RESULTS_DIR)
            
            # Try both JSON and CSV formats
            json_file = query_results_path / f"{path}.json"
            csv_file = query_results_path / f"{path}.csv"
            
            if json_file.exists():
                file_path = json_file
                file_type = "JSON query result"
            elif csv_file.exists():
                file_path = csv_file
                file_type = "CSV query result"
            else:
                return f"Error: No file found for UUID '{path}'. Checked both uploaded attachments and query results."
                
            logger.info(f"Reading query result file: {file_path} ({file_type})")
        else:
            # Regular file path
            file_path = Path(path)
            file_type = "regular file"

        if not file_path.exists():
            return f"Error: File not found at {path}"
        if not file_path.is_file():
            return f"Error: {path} is not a file"

        def read_sync():
            with open(file_path, encoding="utf-8", errors="replace") as f:
                if max_lines > 0:
                    lines = []
                    for i, line in enumerate(f):
                        if i >= max_lines:
                            break
                        lines.append(line)
                    return "".join(lines)
                return f.read()

        content = await asyncio.to_thread(read_sync)
        
        # Add helpful header for query result files
        if UUID_PATTERN.match(path):
            file_size = file_path.stat().st_size
            header = f"**Query Result File ({file_type})**\n"
            header += f"**UUID:** {path}\n"
            header += f"**Size:** {file_size:,} bytes\n"
            header += f"**Path:** {file_path}\n\n"
            header += "**Content:**\n"
            content = header + content
        
        logger.info(f"Read file: Successfully read {len(content)} characters from {file_path}")
        return content
    except Exception as e:
        logger.error(f"Error reading file {path}: {e}")
        return f"Error reading {path}: {str(e)}"


@tool(
    agent="MasterAgent",
    name="list_files",
    description="List files and directories. For uploaded attachments, use the UUID to list the containing directory. The UUID is shown in document headers like 'UUID: abc-123-def'.",
    tags=["file", "filesystem", "list", "directory", "attachment"],
    group="File Operations",
    icon="document-text",
)
async def list_files(directory: str, pattern: Literal["*", "*.txt", "*.csv", "*.json", "*.md", "*.pdf", "*.docx", "*.xlsx"] = "*") -> str:
    """List files in a directory.
    
    Args:
        directory: Path to the directory to list OR UUID of an uploaded attachment (will list the directory containing that file)
        pattern: File pattern to match (default: "*" for all files)
        
    Returns:
        List of files and directories as formatted string
        
    Examples:
        # Regular directory path
        list_files("/home/user/documents")
        
        # Uploaded attachment UUID (lists directory containing the file)
        list_files("b2ecd2c6-3039-4110-bf52-b623a8bf8bd4")
    """
    try:
        # Check if directory parameter is a UUID (attachment ID)
        if UUID_PATTERN.match(directory):
            try:
                file_content = await get_attachment_content(directory)
                if file_content:
                    # Found attachment - get its file path and list that directory
                    metadata = file_content['metadata']
                    attachment_file_path = metadata.get('file_path', '')
                    if attachment_file_path:
                        # Get the directory containing the attachment
                        directory = str(Path(attachment_file_path).parent)
                        logger.info(f"Listing directory for attachment '{metadata['original_name']}': {directory}")
                    else:
                        return f"Error: No file path found for attachment {directory}"
                else:
                    return f"Error: Attachment not found for UUID '{directory}'"
            except Exception as e:
                logger.debug(f"Not an attachment UUID or error reading attachment {directory}: {e}")
                return f"Error: Invalid UUID or attachment not found: {directory}"
        
        dir_path = Path(directory)

        if not dir_path.exists():
            return f"Error: Directory not found at {directory}"
        if not dir_path.is_dir():
            return f"Error: {directory} is not a directory"

        def list_sync():
            search_pattern = os.path.join(directory, pattern)
            files = glob.glob(search_pattern)

            if not files:
                return f"No files found matching {directory}/{pattern}"

            file_list = []
            for file_path in sorted(files):
                path_obj = Path(file_path)
                rel_path = os.path.relpath(file_path, directory)

                if path_obj.is_dir():
                    file_list.append(f"📁 {rel_path}/")
                else:
                    file_list.append(f"📄 {rel_path}")

            return "\n".join(file_list)

        result = await asyncio.to_thread(list_sync)
        logger.info(f"List files: Successfully listed files in {directory} with pattern {pattern}")
        return result
    except Exception as e:
        logger.error(f"Error listing files in {directory}: {e}")
        return f"Error listing files in {directory}: {str(e)}"


@tool(
    agent="MasterAgent",
    name="write_file",
    description="Write or edit files with support for creating new files and targeted edits",
    tags=["file", "filesystem", "write", "edit"],
    group="File Operations",
    icon="document-text",
)
async def write_file(
    path: str,
    operation: str,
    content: str = "",
    old_text: str = "",
    new_text: str = ""
) -> str:
    """Write or edit a file.

    Args:
        path: The file path to write to or edit
        operation: The operation to perform ('write' or 'edit')
        content: Content to write (for write operation)
        old_text: Text to replace (for edit operation)
        new_text: Replacement text (for edit operation)

    Returns:
        Result of the operation as string
    """
    try:
        if operation == "write":
            if not content:
                return "Error: content parameter is required for write operation"
            return await _write_file(path, content)
        elif operation == "edit":
            if not old_text:
                return "Error: old_text parameter is required for edit operation"
            if not new_text:
                return "Error: new_text parameter is required for edit operation"
            return await _edit_file(path, old_text, new_text)
        else:
            logger.error(f"Write file: Unsupported operation '{operation}'")
            return f"Error: Unsupported operation '{operation}'. Use 'write' or 'edit'."
    except Exception as e:
        logger.error(f"Write file operation failed: {e}")
        return f"Error: {str(e)}"


async def _write_file(path: str, content: str) -> str:
    """Write content to a file."""
    try:
        file_path = Path(path)
        os.makedirs(file_path.parent, exist_ok=True)

        def write_sync():
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(content)
            return f"Successfully wrote {len(content)} characters to {path}"

        result = await asyncio.to_thread(write_sync)
        logger.info(f"Write file: {result}")
        return result
    except Exception as e:
        logger.error(f"Error writing to {path}: {e}")
        return f"Error writing to {path}: {str(e)}"


async def _edit_file(path: str, old_text: str, new_text: str) -> str:
    """Make targeted changes to a file."""
    try:
        file_path = Path(path)

        if not file_path.exists():
            return f"Error: File not found at {path}"
        if not file_path.is_file():
            return f"Error: {path} is not a file"

        def edit_sync():
            try:
                with open(file_path, encoding="utf-8", errors="replace") as f:
                    content = f.read()

                if old_text not in content:
                    return f"Error: The specified text was not found in {path}"

                # Count occurrences to warn about multiple matches
                count = content.count(old_text)
                new_content = content.replace(old_text, new_text)
                
                with open(file_path, "w", encoding="utf-8") as f:
                    f.write(new_content)
                
                if count > 1:
                    return f"Warning: Found {count} occurrences. All were replaced in {path}"
                else:
                    return f"Successfully edited {path}"
            except UnicodeDecodeError:
                return f"Error: {path} appears to be a binary file"

        result = await asyncio.to_thread(edit_sync)
        logger.info(f"Edit file: {result}")
        return result
    except Exception as e:
        logger.error(f"Error editing {path}: {e}")
        return f"Error editing {path}: {str(e)}" 