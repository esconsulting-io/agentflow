from __future__ import annotations

from typing import Any, Dict, Optional

from framework.decorators import tool
from framework.base_client import depends_on_client
from config.settings import MASTER_AGENT_NAME
from config.error_handling import ToolError

from .client_singleton import get_gdrive_client


@depends_on_client("gdrive")
@tool(
    agent=MASTER_AGENT_NAME,
    name="list_gdrive_files",
    description="List Google Drive files with optional query and shared drive support.",
    tags=["gdrive", "list", "files"],
    group="Google Drive",
    icon="folder_open",
)
async def list_gdrive_files(q: Optional[str] = None, page_size: int = 50, drive_id: Optional[str] = None) -> Dict[str, Any]:
    client = await get_gdrive_client()
    if client is None:
        raise ToolError("GDrive client not available", tool_name="list_gdrive_files")
    result = await client.list_files(q=q, page_size=page_size, drive_id=drive_id)
    return result


@depends_on_client("gdrive")
@tool(
    agent=MASTER_AGENT_NAME,
    name="upload_gdrive_file",
    description="Upload a file to Google Drive using either a local path or base64 content.",
    tags=["gdrive", "upload", "files"],
    group="Google Drive",
    icon="arrow_up_tray",
)
async def upload_gdrive_file(
    name: str,
    mime_type: str,
    parent_id: Optional[str] = None,
    content_path: Optional[str] = None,
    content_base64: Optional[str] = None,
) -> Dict[str, Any]:
    client = await get_gdrive_client()
    if client is None:
        raise ToolError("GDrive client not available", tool_name="upload_gdrive_file")
    result = await client.upload_file(
        name=name,
        mime_type=mime_type,
        parent_id=parent_id,
        content_path=content_path,
        content_base64=content_base64,
    )
    return result


@depends_on_client("gdrive")
@tool(
    agent=MASTER_AGENT_NAME,
    name="download_gdrive_file",
    description="Download a Google Drive file to disk or return base64 if small.",
    tags=["gdrive", "download", "files"],
    group="Google Drive",
    icon="arrow_down_tray",
)
async def download_gdrive_file(
    file_id: str,
    dest_path: Optional[str] = None,
    as_base64_if_small: bool = True,
    size_limit_mb: int = 10,
) -> Dict[str, Any]:
    client = await get_gdrive_client()
    if client is None:
        raise ToolError("GDrive client not available", tool_name="download_gdrive_file")
    result = await client.download_file(
        file_id=file_id,
        dest_path=dest_path,
        as_base64_if_small=as_base64_if_small,
        size_limit_mb=size_limit_mb,
    )
    return result


@depends_on_client("gdrive")
@tool(
    agent=MASTER_AGENT_NAME,
    name="delete_gdrive_file",
    description="Delete or trash a Google Drive file by ID.",
    tags=["gdrive", "delete", "files"],
    group="Google Drive",
    icon="trash",
)
async def delete_gdrive_file(file_id: str, permanently: bool = False) -> Dict[str, Any]:
    client = await get_gdrive_client()
    if client is None:
        raise ToolError("GDrive client not available", tool_name="delete_gdrive_file")
    result = await client.delete_file(file_id=file_id, permanently=permanently)
    return result


@depends_on_client("gdrive")
@tool(
    agent=MASTER_AGENT_NAME,
    name="export_gdrive_file",
    description="Export a Google Doc/Sheet/Slide to pdf, docx, or txt. Returns base64 or saves to disk.",
    tags=["gdrive", "export", "files"],
    group="Google Drive",
    icon="document_arrow_down",
)
async def export_gdrive_file(
    file_id: str,
    export_format: str,
    dest_path: Optional[str] = None,
    as_base64_if_small: bool = True,
    size_limit_mb: int = 10,
) -> Dict[str, Any]:
    client = await get_gdrive_client()
    if client is None:
        raise ToolError("GDrive client not available", tool_name="export_gdrive_file")
    result = await client.export_file(
        file_id=file_id,
        export_format=export_format,
        dest_path=dest_path,
        as_base64_if_small=as_base64_if_small,
        size_limit_mb=size_limit_mb,
    )
    return result


