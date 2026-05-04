"""File operation tools for reading, writing, and listing files."""

import glob
import logging
import os
from pathlib import Path
import re
from typing import Literal

from fastapi import HTTPException

from config.settings import MAIN_AGENT_NAME
from framework.attachments import get_attachment_content, search_attachment_files
from framework.context.tool_context import get_is_tenant_admin, get_tenant_id, get_user_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.services.access_control_service import require_conversation_access
from framework.utils.timeout_utils import run_with_timeout

# Setup logger for this module
logger = logging.getLogger(__name__)

# Type alias for file operation enum - generates proper OpenAI schema enum
FileOperation = Literal["write", "edit"]

# UUID pattern for detecting query result file UUIDs
UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
QUERY_RESULTS_DIR = Path("uploads/query_results")
TOOL_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]


async def _filter_authorized_attachment_results(results: list[dict]) -> list[dict]:
    """Apply request-scoped attachment visibility for tool results."""
    if get_is_tenant_admin():
        return results

    user_id = get_user_id()
    if not user_id:
        raise ToolError(tool_name="search_attachments", message="User context is required to search attachments")

    visible: list[dict] = []
    conversation_visibility: dict[str, bool] = {}
    for file_info in results:
        conversation_id = str(file_info.get("conversation_id") or "").strip()
        if conversation_id:
            allowed = conversation_visibility.get(conversation_id)
            if allowed is None:
                try:
                    await require_conversation_access(conversation_id, user_id)
                    allowed = True
                except HTTPException as exc:
                    logger.debug(f"Hiding unauthorized attachment from search results: {exc}")
                    allowed = False
                conversation_visibility[conversation_id] = allowed
            if not allowed:
                continue
            visible.append(file_info)
            continue

        if file_info.get("uploaded_by_user_id") == user_id:
            visible.append(file_info)

    return visible


def _resolve_workspace_path(path: str, *, allow_missing: bool = False) -> Path:
    """Resolve a path and ensure it stays inside the tool workspace root."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Path is required")

    candidate = Path(path.strip()).expanduser()
    resolved = (TOOL_WORKSPACE_ROOT / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()

    try:
        resolved.relative_to(TOOL_WORKSPACE_ROOT)
    except ValueError as exc:
        raise ValueError(f"Path '{path}' is outside the allowed workspace root '{TOOL_WORKSPACE_ROOT}'") from exc

    if not allow_missing and not resolved.exists():
        raise FileNotFoundError(f"Path not found: {resolved}")

    return resolved


@tool(
    agent=MAIN_AGENT_NAME,
    name="read_file",
    label="Read File",
    description=(
        "Read file contents using UUID or file path. IMPORTANT: For uploaded attachments, "
        "use the UUID (shown in document headers like 'UUID: abc-123-def'), NOT the filename. "
        "Also supports SQL query result UUIDs."
    ),
    tags=["file", "filesystem", "read", "uuid", "attachment"],
    group="File Operations",
    icon="aws_s3",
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
            # First resolve query result UUIDs deterministically.
            query_results_path = TOOL_WORKSPACE_ROOT / QUERY_RESULTS_DIR
            json_file = query_results_path / f"{path}.json"
            csv_file = query_results_path / f"{path}.csv"

            if json_file.exists():
                file_path = json_file
                file_type = "JSON query result"
            elif csv_file.exists():
                file_path = csv_file
                file_type = "CSV query result"
            else:
                # If not a query result UUID, treat as attachment UUID.
                tenant_id = get_tenant_id()
                if not tenant_id:
                    raise ToolError(
                        tool_name="read_file",
                        message=f"Tenant context is required to read attachment UUID '{path}'",
                    )

                file_content = await get_attachment_content(path)
                if not file_content:
                    raise ToolError(tool_name="read_file", message=f"Attachment not found for UUID '{path}'")

                metadata = file_content["metadata"]
                content = file_content["content"]

                result_parts = [
                    f"**Uploaded File:** {metadata['original_name']} ({metadata['file_type']})",
                    f"**Size:** {metadata['file_size']:,} bytes",
                    f"**Uploaded:** {metadata['uploaded_at'][:19].replace('T', ' ')}",
                    f"**Summary:** {content['summary']}",
                    "",
                    "**Content:**",
                    content["text"],
                ]

                full_content = "\n".join(result_parts)

                # Apply max_lines limit if specified
                if max_lines > 0:
                    lines = full_content.split("\n")
                    if len(lines) > max_lines:
                        limited_lines = lines[:max_lines]
                        limited_lines.append(f"... [truncated, showing first {max_lines} lines] ...")
                        full_content = "\n".join(limited_lines)

                logger.info(f"Read uploaded attachment: {metadata['original_name']} (ID: {path})")
                return full_content

            logger.info(f"Reading query result file: {file_path} ({file_type})")
        else:
            # Regular file path
            file_path = _resolve_workspace_path(path)
            file_type = "regular file"

        if not file_path.exists():
            raise ToolError(tool_name="read_file", message=f"File not found at {path}")
        if not file_path.is_file():
            raise ToolError(tool_name="read_file", message=f"{path} is not a file")

        def read_sync():
            with open(file_path, encoding="utf-8", errors="replace") as f:
                if max_lines > 0:
                    # Read first max_lines if present; if file has long/no-newline lines, cap characters
                    lines = []
                    for i, line in enumerate(f):
                        if i >= max_lines:
                            break
                        lines.append(line)
                    content = "".join(lines)
                    if len(content) == 0:
                        raise ValueError(
                            f"File '{path}' appears to be a single line exceeding {max_lines} lines. "
                            "Cannot read such large files. Consider processing the file in chunks."
                        )
                    # Always cap limited reads to a reasonable size to ensure it's shorter
                    if len(content) > 10000:
                        content = content[:10000]
                    return content
                else:
                    content = f.read()
                    return content

        content = await run_with_timeout(
            read_sync,
            timeout_type="file_operations",
            wrap_errors=False,
        )

        # If a line-limited read returned a single extremely long line (common for large files
        # without newlines), ensure the limited read is actually shorter by truncating to a safe
        # character cap. This satisfies integration tests expecting limited reads to be shorter
        # even for single-line files.
        if max_lines > 0 and isinstance(content, str) and "\n" not in content:
            char_cap = 10000
            if len(content) > char_cap:
                content = content[:char_cap] + f"... [truncated to first {char_cap} chars due to single-line file] ..."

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
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Error reading file {path}: {e}")
        raise ToolError(tool_name="read_file", message=f"Error reading {path}: {e}") from e


@tool(
    agent=MAIN_AGENT_NAME,
    name="list_directory",
    label="List Directory",
    description=(
        "List files and directories in a filesystem path with detailed metadata "
        "(size, date, type). For uploaded attachments, use search_attachments instead."
    ),
    tags=["file", "filesystem", "list", "directory", "browse"],
    group="File Operations",
    icon="folder",
)
async def list_directory(
    directory: str,
    pattern: Literal["*", "*.txt", "*.csv", "*.json", "*.md", "*.pdf", "*.docx", "*.xlsx"] = "*",
    show_details: bool = True,
) -> str:
    """List files in a filesystem directory with detailed metadata.

    Args:
        directory: Path to the directory to list
        pattern: File pattern to match (default: "*" for all files)
        show_details: Include file size, date, and type information (default: True)

    Returns:
        List of files and directories with metadata as formatted string

    Examples:
        # List current directory with details
        list_directory(".")

        # List specific directory
        list_directory("/home/user/documents")

        # Filter for specific file types
        list_directory(".", "*.csv")

    Note: For uploaded attachments, use search_attachments instead.
    """
    try:
        # Check if directory parameter is a UUID (attachment ID)
        if UUID_PATTERN.match(directory):
            tenant_id = get_tenant_id()
            if not tenant_id:
                raise ToolError(
                    tool_name="list_directory",
                    message=f"Tenant context is required to resolve attachment UUID '{directory}'",
                )

            file_content = await get_attachment_content(directory)
            if not file_content:
                raise ToolError(tool_name="list_directory", message=f"Attachment not found for UUID '{directory}'")

            # Found attachment - get its file path and list that directory
            metadata = file_content["metadata"]
            attachment_file_path = metadata.get("file_path", "")
            if attachment_file_path:
                # Get the directory containing the attachment
                directory = str(_resolve_workspace_path(str(Path(attachment_file_path).parent)))
                logger.info(f"Listing directory for attachment '{metadata['original_name']}': {directory}")
            else:
                raise ToolError(tool_name="list_directory", message=f"No file path found for attachment {directory}")

        dir_path = _resolve_workspace_path(directory)

        if not dir_path.exists():
            raise ToolError(tool_name="list_directory", message=f"Directory not found at {directory}")
        if not dir_path.is_dir():
            raise ToolError(tool_name="list_directory", message=f"{directory} is not a directory")

        def list_sync():
            search_pattern = os.path.join(str(dir_path), pattern)
            files = glob.glob(search_pattern)

            if not files:
                return f"No files found matching {dir_path}/{pattern}"

            file_list = []
            for file_path in sorted(files):
                path_obj = Path(file_path)
                try:
                    path_obj.resolve().relative_to(TOOL_WORKSPACE_ROOT)
                except ValueError:
                    continue
                rel_path = os.path.relpath(file_path, str(dir_path))

                if path_obj.is_dir():
                    if show_details:
                        # Count files in directory
                        try:
                            dir_files = list(path_obj.iterdir())
                            file_count = len([f for f in dir_files if f.is_file()])
                            dir_count = len([f for f in dir_files if f.is_dir()])
                            details = (
                                f" ({file_count} files, {dir_count} dirs)" if file_count > 0 or dir_count > 0 else ""
                            )
                            file_list.append(f"📁 {rel_path}/{details}")
                        except (PermissionError, OSError):
                            file_list.append(f"📁 {rel_path}/")
                    else:
                        file_list.append(f"📁 {rel_path}/")
                else:
                    if show_details:
                        try:
                            stat = path_obj.stat()
                            size = stat.st_size
                            mtime = stat.st_mtime

                            # Format file size
                            if size < 1024:
                                size_str = f"{size}B"
                            elif size < 1024 * 1024:
                                size_str = f"{size / 1024:.1f}KB"
                            elif size < 1024 * 1024 * 1024:
                                size_str = f"{size / (1024 * 1024):.1f}MB"
                            else:
                                size_str = f"{size / (1024 * 1024 * 1024):.1f}GB"

                            # Format date
                            import datetime

                            date_str = datetime.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")

                            # Get file extension
                            ext = path_obj.suffix.lower()

                            file_list.append(f"📄 {rel_path} ({size_str}, {ext}, {date_str})")
                        except (PermissionError, OSError):
                            file_list.append(f"📄 {rel_path}")
                    else:
                        file_list.append(f"📄 {rel_path}")

            return "\n".join(file_list)

        result = await run_with_timeout(
            list_sync,
            timeout_type="file_operations",
            wrap_errors=False,
        )
        logger.info(f"List files: Successfully listed files in {dir_path} with pattern {pattern}")
        return result
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Error listing files in {directory}: {e}")
        raise ToolError(tool_name="list_directory", message=f"Error listing files in {directory}: {e}") from e


@tool(
    agent=MAIN_AGENT_NAME,
    name="write_file",
    label="Write File",
    description="Write or edit files with support for creating new files and targeted edits",
    tags=["file", "filesystem", "write", "edit"],
    group="File Operations",
    icon="document_text",
)
async def write_file(
    path: str, operation: FileOperation, content: str = "", old_text: str = "", new_text: str = ""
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
                raise ToolError(tool_name="write_file", message="content parameter is required for write operation")
            return await _write_file(path, content)
        elif operation == "edit":
            if not old_text:
                raise ToolError(tool_name="write_file", message="old_text parameter is required for edit operation")
            if not new_text:
                raise ToolError(tool_name="write_file", message="new_text parameter is required for edit operation")
            return await _edit_file(path, old_text, new_text)
        else:
            raise ToolError(
                tool_name="write_file",
                message=f"Unsupported operation '{operation}'. Use 'write' or 'edit'.",
            )
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Write file operation failed: {e}")
        raise ToolError(tool_name="write_file", message=f"Write file operation failed: {e}") from e


@tool(
    agent=MAIN_AGENT_NAME,
    name="search_attachments",
    label="Search Attachments",
    description=(
        "Search uploaded file attachments by name, type, or conversation. "
        "Shows rich metadata including file IDs, sizes, and summaries."
    ),
    tags=["file", "attachment", "search", "upload"],
    group="File Operations",
    icon="aws_s3",
)
async def search_attachments(query: str = "", file_type: str = "", conversation_id: str = "", limit: int = 10) -> str:
    """Search for uploaded file attachments matching the criteria.

    Args:
        query: Search query for file names (optional)
        file_type: Filter by file type (.pdf, .csv, .txt, .docx, etc.)
        conversation_id: Filter by conversation ID
        limit: Maximum number of results to return (default: 10)

    Returns:
        List of matching attachments with metadata

    Examples:
        # Find all uploaded files
        search_attachments()

        # Search for files by name
        search_attachments("sales")

        # Filter by file type
        search_attachments(file_type=".csv")

        # Search in specific conversation
        search_attachments(conversation_id="conv-123")
    """
    try:
        tenant_id = get_tenant_id()
        if not tenant_id:
            raise ToolError(tool_name="search_attachments", message="Tenant context is required")

        # Extract agent_id from context if available (will be passed by framework)
        # For now, we'll search across all agents
        results = await search_attachment_files(
            query=query,
            file_type=file_type,
            conversation_id=conversation_id,
            agent_id="",  # Empty means search all agents
            limit=limit,
            tenant=tenant_id,
        )
        results = await _filter_authorized_attachment_results(results)

        if not results:
            if query or file_type or conversation_id:
                return (
                    f"No attachments found matching your criteria. Search parameters: "
                    f"query='{query}', file_type='{file_type}', "
                    f"conversation_id='{conversation_id}'"
                )
            else:
                return "No file attachments have been uploaded yet. Upload files first to see them here."

        # Format results with rich metadata
        result_lines = [f"Found {len(results)} attachment(s):\n"]

        for i, file_info in enumerate(results, 1):
            # Format file size
            size = file_info["file_size"]
            estimated_tokens = file_info.get("estimated_tokens")
            tokens_display = f"{estimated_tokens:,}" if isinstance(estimated_tokens, int) else "unknown"
            if size < 1024:
                size_str = f"{size}B"
            elif size < 1024 * 1024:
                size_str = f"{size / 1024:.1f}KB"
            elif size < 1024 * 1024 * 1024:
                size_str = f"{size / (1024 * 1024):.1f}MB"
            else:
                size_str = f"{size / (1024 * 1024 * 1024):.1f}GB"

            # Format upload date
            upload_date = file_info["uploaded_at"][:19].replace("T", " ")

            result_lines.append(
                f"{i}. **{file_info['original_name']}** ({file_info['file_type']})\n"
                f"   📄 File ID: `{file_info['file_id']}`\n"
                f"   📊 Size: {size_str} (~{tokens_display} tokens)\n"
                f"   📝 Summary: {file_info['summary']}\n"
                f"   📅 Uploaded: {upload_date}\n"
            )

        result_lines.append('\n💡 **Tip**: Use `read_file("<file_id>")` to read any of these files.')

        return "\n".join(result_lines)

    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Error searching attachments: {e}")
        raise ToolError(tool_name="search_attachments", message=f"Error searching attachments: {e}") from e


async def _write_file(path: str, content: str) -> str:
    """Write content to a file."""
    file_path = _resolve_workspace_path(path, allow_missing=True)
    os.makedirs(file_path.parent, exist_ok=True)

    def write_sync():
        with open(file_path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"Successfully wrote {len(content)} characters to {path}"

    result = await run_with_timeout(
        write_sync,
        timeout_type="file_operations",
        wrap_errors=False,
    )
    logger.info(f"Write file: {result}")
    return result


async def _edit_file(path: str, old_text: str, new_text: str) -> str:
    """Make targeted changes to a file."""
    file_path = _resolve_workspace_path(path, allow_missing=True)

    if not file_path.exists():
        raise ToolError(tool_name="write_file", message=f"File not found at {path}")
    if not file_path.is_file():
        raise ToolError(tool_name="write_file", message=f"{path} is not a file")

    def edit_sync():
        with open(file_path, encoding="utf-8", errors="replace") as f:
            content = f.read()

        if old_text not in content:
            raise ToolError(tool_name="write_file", message=f"The specified text was not found in {path}")

        count = content.count(old_text)
        new_content = content.replace(old_text, new_text)

        with open(file_path, "w", encoding="utf-8") as f:
            f.write(new_content)

        if count > 1:
            return f"Warning: Found {count} occurrences. All were replaced in {path}"
        else:
            return f"Successfully edited {path}"

    result = await run_with_timeout(
        edit_sync,
        timeout_type="file_operations",
        wrap_errors=False,
    )
    logger.info(f"Edit file: {result}")
    return result
