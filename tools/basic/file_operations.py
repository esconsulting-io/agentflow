"""File operation tools for reading, writing, and listing files."""

import asyncio
import glob
import os
from pathlib import Path
import logging

from framework.decorators import tool

# Setup logger for this module
logger = logging.getLogger(__name__)


@tool(
    agent="MasterAgent",
    name="read_file",
    description="Read the contents of a file with optional line limits",
    tags=["file", "filesystem", "read"],
    group="File Operations"
)
async def read_file(path: str, max_lines: int = 0) -> str:
    """Read a file from disk.
    
    Args:
        path: Path to the file to read
        max_lines: Maximum number of lines to read (0 means read entire file)
        
    Returns:
        File contents as string
    """
    try:
        file_path = Path(path)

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
        logger.info(f"Read file: Successfully read {len(content)} characters from {path}")
        return content
    except Exception as e:
        logger.error(f"Error reading file {path}: {e}")
        return f"Error reading {path}: {str(e)}"


@tool(
    agent="MasterAgent",
    name="list_files",
    description="List files and directories in a directory with optional pattern matching",
    tags=["file", "filesystem", "list", "directory"],
    group="File Operations"
)
async def list_files(directory: str, pattern: str = "*") -> str:
    """List files in a directory.
    
    Args:
        directory: Path to the directory to list
        pattern: File pattern to match (default: "*" for all files)
        
    Returns:
        List of files and directories as formatted string
    """
    try:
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
    group="File Operations"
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