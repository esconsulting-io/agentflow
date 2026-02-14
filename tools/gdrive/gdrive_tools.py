from __future__ import annotations

import base64
import os
import uuid
from pathlib import Path
from typing import Any

from framework.exceptions import ToolError
from config.settings import MASTER_AGENT_NAME
from framework.attachments.ingestion import ingest_file
from framework.base_client import depends_on_client
from framework.decorators import tool
from tools.gdrive.client_singleton import get_gdrive_client


# @depends_on_client("gdrive")
# @tool(
#     agent=MASTER_AGENT_NAME,
#     name="list_gdrive_files",
#     description="List Google Drive files using a Drive v3 'q' query. See q param for format.",
#     tags=["gdrive", "list", "files"],
#     group="Google Drive",
#     icon="google_drive",
# )
# async def list_gdrive_files(q: str | None = None, page_size: int = 50, drive_id: str | None = None) -> dict[str, Any]:
#     """
#     List Google Drive files using the Drive v3 `q` parameter.

#     q (how to format):
#     - Use valid Drive v3 query syntax, e.g.:
#       - name contains 'pricing' or name contains 'price'
#       - mimeType = 'application/vnd.google-apps.spreadsheet' and name contains 'pricing'
#       - 'your-folder-id' in parents and name contains 'pricing'
#     - Logical operators: and, or (lowercase)
#     - Values must be in single quotes

#     Args:
#         q: Drive v3 `q` string (see format above). Example: "name contains 'pricing' or name contains 'price'".
#         page_size: Max results per page (default 50; Drive caps at 100).
#         drive_id: Optional Shared Drive ID to scope the search.
#     """
#     client = await get_gdrive_client()
#     if client is None:
#         raise ToolError("GDrive client not available", tool_name="list_gdrive_files")
#     result = await client.list_files(q=q, page_size=page_size, drive_id=drive_id)
#     return result


# @depends_on_client("gdrive")
# @tool(
#     agent=MASTER_AGENT_NAME,
#     name="upload_gdrive_file",
#     description="Upload a file to Google Drive using either a local path or base64 content.",
#     tags=["gdrive", "upload", "files"],
#     group="Google Drive",
#     icon="google_drive",
# )
# async def upload_gdrive_file(
#     name: str,
#     mime_type: str,
#     parent_id: str | None = None,
#     content_path: str | None = None,
#     content_base64: str | None = None,
# ) -> dict[str, Any]:
#     """
#     Upload a file to Google Drive using either a local path or base64 content.

#     Args:
#         name: Desired file name in Drive (e.g., "report.txt").
#         mime_type: MIME type of the file (e.g., "text/plain", "application/pdf").
#         parent_id: Optional folder ID to place the file in (use a Drive folder ID).
#         content_path: Absolute path on the server to read bytes from.
#         content_base64: Base64-encoded file bytes. Provide this if not using content_path.

#     Notes:
#         - Exactly one of content_path or content_base64 must be provided.
#         - For Shared Drives, ensure the service account has access to the target folder.
#     """
#     client = await get_gdrive_client()
#     if client is None:
#         raise ToolError("GDrive client not available", tool_name="upload_gdrive_file")
#     result = await client.upload_file(
#         name=name,
#         mime_type=mime_type,
#         parent_id=parent_id,
#         content_path=content_path,
#         content_base64=content_base64,
#     )
#     return result


# @depends_on_client("gdrive")
# @tool(
#     agent=MASTER_AGENT_NAME,
#     name="download_gdrive_file",
#     description="Download a Google Drive file to disk or return base64 if small.",
#     tags=["gdrive", "download", "files"],
#     group="Google Drive",
#     icon="google_drive",
# )
# async def download_gdrive_file(
#     file_id: str,
#     dest_path: str | None = None,
#     as_base64_if_small: bool = True,
#     size_limit_mb: int = 10,
# ) -> dict[str, Any]:
#     """
#     Download a Drive file by ID.

#     Args:
#         file_id: The Drive file ID to download.
#         dest_path: If provided, save the file to this absolute path on the server.
#         as_base64_if_small: If True and dest_path is not set, return base64 only when file size <= size_limit_mb.
#         size_limit_mb: Size threshold (in MB) for inline base64 return when no dest_path is provided.

#     Notes:
#         - If dest_path is omitted and the file is larger than size_limit_mb, the call will error; provide dest_path.
#         - Use export_gdrive_file for Google Docs/Sheets/Slides format conversions.
#     """
#     client = await get_gdrive_client()
#     if client is None:
#         raise ToolError("GDrive client not available", tool_name="download_gdrive_file")
#     result = await client.download_file(
#         file_id=file_id,
#         dest_path=dest_path,
#         as_base64_if_small=as_base64_if_small,
#         size_limit_mb=size_limit_mb,
#     )
#     return result


# @depends_on_client("gdrive")
# @tool(
#     agent=MASTER_AGENT_NAME,
#     name="delete_gdrive_file",
#     description="Delete or trash a Google Drive file by ID.",
#     tags=["gdrive", "delete", "files"],
#     group="Google Drive",
#     icon="google_drive",
# )
# async def delete_gdrive_file(file_id: str, permanently: bool = False) -> dict[str, Any]:
#     """
#     Delete or trash a file by ID.

#     Args:
#         file_id: The Drive file ID to remove.
#         permanently: If True, delete permanently. If False (default), move to Trash.
#     """
#     client = await get_gdrive_client()
#     if client is None:
#         raise ToolError("GDrive client not available", tool_name="delete_gdrive_file")
#     result = await client.delete_file(file_id=file_id, permanently=permanently)
#     return result


# @depends_on_client("gdrive")
# @tool(
#     agent=MASTER_AGENT_NAME,
#     name="export_gdrive_file",
#     description="Export a Google Doc/Sheet/Slide to pdf, docx, txt, or csv (Sheets only). By default uploads the exported file to S3 and returns an attachment_id (use read_file on it).",
#     tags=["gdrive", "export", "files"],
#     group="Google Drive",
#     icon="google_drive",
# )
# async def export_gdrive_file(
#     file_id: str,
#     export_format: str,
#     dest_path: str | None = None,
#     as_base64_if_small: bool = True,
#     size_limit_mb: int = 10,
#     ingest_to_s3: bool = True,
#     agent_id: str | None = None,
#     conversation_id: str | None = None,
#     filename: str | None = None,
# ) -> dict[str, Any]:
#     """
#     Export a Google Doc/Sheet/Slide to pdf, docx, txt, or csv (Sheets only).

#     Args:
#         file_id: The Drive file ID to export (must be a Google Workspace file).
#         export_format: One of: "pdf", "docx", "txt", "csv" (csv is Sheets-only; exports first sheet).
#         dest_path: If provided, save the exported bytes to this absolute path on the server.
#         as_base64_if_small: If True and dest_path omitted, return base64 only when output size <= size_limit_mb.
#         size_limit_mb: Size threshold (in MB) for inline base64 return when no dest_path is provided.

#     Notes:
#         - docx and txt are supported for Google Docs only.
#         - pdf is supported for Google Docs/Sheets/Slides.
#         - For non-Google files (e.g., PDFs already), use download_gdrive_file instead.
#     """
#     client = await get_gdrive_client()
#     if client is None:
#         raise ToolError("GDrive client not available", tool_name="export_gdrive_file")
#     result = await client.export_file(
#         file_id=file_id,
#         export_format=export_format,
#         dest_path=dest_path,
#         as_base64_if_small=as_base64_if_small,
#         size_limit_mb=size_limit_mb,
#     )

#     # If not ingesting to S3, return the export result directly
#     if not ingest_to_s3:
#         return result

#     # Ingest the exported file into attachments (uploads to S3 and returns a file_id)
#     # Determine local path to ingest
#     local_path: str | None = None
#     if isinstance(result, dict) and result.get("saved_to"):
#         local_path = result["saved_to"]
#     elif isinstance(result, dict) and result.get("content_base64"):
#         # Write to temp file
#         # Determine file extension from export_format
#         ext_map = {"pdf": ".pdf", "docx": ".docx", "txt": ".txt", "csv": ".csv"}
#         ext = ext_map.get(export_format.lower(), "")
#         # Build a safe filename
#         exported_name = filename or (result.get("file", {}).get("name") or f"export_{file_id}")
#         safe_name = "".join(c for c in exported_name if c not in '\\/:*?"<>|\n\r\t').strip() or f"export_{file_id}"
#         temp_dir = Path("uploads/temp")
#         temp_dir.mkdir(parents=True, exist_ok=True)
#         temp_path = temp_dir / f"{uuid.uuid4().hex}_{safe_name}{ext}"
#         raw = base64.b64decode(result["content_base64"])
#         with open(temp_path, "wb") as f:
#             f.write(raw)
#         local_path = str(temp_path)
#     else:
#         # No content returned; cannot ingest
#         return result

#     # Prepare ingest metadata
#     exported_name = filename or (result.get("file", {}).get("name") or f"export_{file_id}")
#     ext_map = {"pdf": ".pdf", "docx": ".docx", "txt": ".txt", "csv": ".csv"}
#     ext = ext_map.get(export_format.lower(), "")
#     original_filename = f"{exported_name}{ext}"

#     # Fallbacks for agent/conversation to ensure we can ingest
#     use_agent_id = agent_id or "universal"
#     use_conversation_id = conversation_id or "exports"

#     try:
#         ingested = await ingest_file(
#             file_path=local_path,
#             original_filename=original_filename,
#             agent_id=use_agent_id,
#             conversation_id=use_conversation_id,
#         )
#     except Exception as e:
#         raise ToolError(
#             message=f"Failed to ingest exported file to S3: {e}",
#             tool_name="export_gdrive_file",
#             details={"local_path": local_path},
#             is_retryable=False,
#         )
#     finally:
#         # Clean up temp file if we created one
#         try:
#             if isinstance(result, dict) and result.get("content_base64") and local_path and os.path.exists(local_path):
#                 os.remove(local_path)
#         except Exception:
#             pass

#     # Return attachment info so the LLM can call read_file with the attachment_id
#     return {
#         "file": result.get("file"),
#         "export_format": export_format,
#         "attachment_id": ingested.get("file_id"),
#         "s3_key": ingested.get("metadata", {}).get("s3_key"),
#         "original_filename": original_filename,
#         "drive_web_view_url": (result.get("file", {}) or {}).get("webViewLink"),
#     }
