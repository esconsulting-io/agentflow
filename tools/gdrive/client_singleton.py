from __future__ import annotations

import base64
import io
import json
import logging
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from framework.base_client import BaseClientSingleton, client
from framework.utils.timeout_utils import run_with_timeout

logger = logging.getLogger(__name__)


def _load_service_account_credentials():
    """Load Google service account credentials from env.

    Supports either GOOGLE_APPLICATION_CREDENTIALS file path or
    GDRIVE_SERVICE_ACCOUNT_JSON containing the JSON string.
    Optionally supports domain-wide delegation via GDRIVE_IMPERSONATE_USER.
    """
    # Load .env from the agentflow package root to be robust against varying CWDs
    # Only load from the explicit agentflow/.env if it exists; otherwise rely on process env
    try:
        agentflow_root = Path(__file__).resolve().parents[2]  # .../agentflow/tools/gdrive -> agentflow
        env_path = agentflow_root / ".env"
        if env_path.exists():
            load_dotenv(dotenv_path=str(env_path), override=True)
    except Exception:
        # If path resolution fails, skip loading and rely on process environment
        pass

    # Lazy import to avoid hard dependency if not used
    from google.oauth2 import service_account

    creds_json_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    creds_json_inline = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON")
    scopes_env = os.getenv("GDRIVE_SCOPES")
    scopes = (
        [s.strip() for s in scopes_env.split(",") if s.strip()]
        if scopes_env
        else ["https://www.googleapis.com/auth/drive"]
    )

    if creds_json_path and os.path.exists(creds_json_path):
        credentials = service_account.Credentials.from_service_account_file(
            creds_json_path,
            scopes=scopes,
        )
    elif creds_json_inline:
        try:
            info = json.loads(creds_json_inline)
        except Exception as e:
            raise ValueError("GDRIVE_SERVICE_ACCOUNT_JSON is not valid JSON") from e
        credentials = service_account.Credentials.from_service_account_info(
            info,
            scopes=scopes,
        )
    else:
        raise ValueError(
            "Missing Google service account credentials. Set GOOGLE_APPLICATION_CREDENTIALS or GDRIVE_SERVICE_ACCOUNT_JSON."
        )

    impersonate = os.getenv("GDRIVE_IMPERSONATE_USER")
    if impersonate:
        credentials = credentials.with_subject(impersonate)

    return credentials


class GDriveClient:
    """Thin wrapper around Google Drive v3 client with minimal helpers."""

    def __init__(self) -> None:
        from googleapiclient.discovery import build

        self._credentials = _load_service_account_credentials()
        # cache_discovery False to avoid cache filesystem writes
        self._service = build("drive", "v3", credentials=self._credentials, cache_discovery=False)

        # shared drives defaults
        self._default_drive_id: str | None = os.getenv("GDRIVE_DEFAULT_DRIVE_ID")
        self._include_all_drives: bool = os.getenv("GDRIVE_INCLUDE_ALL_DRIVES", "true").lower() == "true"

    # ---------- Helpers ----------
    def _drive_flags(self, drive_id: str | None = None) -> dict[str, Any]:
        flags: dict[str, Any] = {}
        use_all = self._include_all_drives
        if use_all:
            flags["supportsAllDrives"] = True
            flags["includeItemsFromAllDrives"] = True
        if drive_id or self._default_drive_id:
            flags["corpora"] = "drive"
            flags["driveId"] = drive_id or self._default_drive_id
            flags["supportsAllDrives"] = True
            flags["includeItemsFromAllDrives"] = True
        return flags

    # ---------- Ops ----------
    async def list_files(
        self, q: str | None = None, page_size: int = 50, drive_id: str | None = None
    ) -> dict[str, Any]:
        def _do() -> dict[str, Any]:
            params: dict[str, Any] = {
                "pageSize": page_size,
                "fields": "files(id,name,mimeType,parents,modifiedTime,size,webViewLink,webContentLink),nextPageToken",
            }
            if q:
                params["q"] = q
            params.update(self._drive_flags(drive_id))
            return self._service.files().list(**params).execute()

        return await run_with_timeout(_do, timeout_type="general", wrap_errors=False)

    async def upload_file(
        self,
        name: str,
        mime_type: str,
        parent_id: str | None = None,
        content_path: str | None = None,
        content_base64: str | None = None,
    ) -> dict[str, Any]:
        from googleapiclient.http import MediaFileUpload, MediaIoBaseUpload

        if not content_path and not content_base64:
            raise ValueError("Provide either content_path or content_base64")

        media = None
        if content_path:
            media = MediaFileUpload(content_path, mimetype=mime_type, resumable=False)
        else:
            raw = base64.b64decode(content_base64 or "")
            media = MediaIoBaseUpload(io.BytesIO(raw), mimetype=mime_type, resumable=False)

        body: dict[str, Any] = {"name": name}
        if parent_id:
            body["parents"] = [parent_id]

        def _do() -> dict[str, Any]:
            return (
                self._service.files()
                .create(
                    body=body,
                    media_body=media,
                    fields="id,name,mimeType,parents,webViewLink,webContentLink",
                    supportsAllDrives=True,
                )
                .execute()
            )

        return await run_with_timeout(_do, timeout_type="general", wrap_errors=False)

    async def download_file(
        self,
        file_id: str,
        dest_path: str | None = None,
        as_base64_if_small: bool = True,
        size_limit_mb: int = 10,
    ) -> dict[str, Any]:
        from googleapiclient.http import MediaIoBaseDownload

        def _get_meta() -> dict[str, Any]:
            return (
                self._service.files()
                .get(
                    fileId=file_id,
                    fields="id,name,size,mimeType,webViewLink,webContentLink",
                    supportsAllDrives=True,
                )
                .execute()
            )

        meta = await run_with_timeout(_get_meta, timeout_type="general", wrap_errors=False)

        def _download_to_bytes() -> bytes:
            buf = io.BytesIO()
            request = self._service.files().get_media(fileId=file_id)
            downloader = MediaIoBaseDownload(buf, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()
            return buf.getvalue()

        if dest_path:
            data = await run_with_timeout(_download_to_bytes, timeout_type="general", wrap_errors=False)
            with open(dest_path, "wb") as f:
                f.write(data)
            return {"file": meta, "saved_to": dest_path}

        # No dest_path; return base64 for small files
        if as_base64_if_small:
            size = int(meta.get("size")) if meta.get("size") else 0
            if size <= size_limit_mb * 1024 * 1024:
                data = await run_with_timeout(_download_to_bytes, timeout_type="general", wrap_errors=False)
                return {
                    "file": meta,
                    "content_base64": base64.b64encode(data).decode("utf-8"),
                }

        # Fallback: require dest_path
        raise ValueError("File too large for inline return; provide dest_path to save to disk")

    async def delete_file(self, file_id: str, permanently: bool = False) -> dict[str, Any]:
        def _trash() -> None:
            self._service.files().update(fileId=file_id, body={"trashed": True}, supportsAllDrives=True).execute()

        def _delete() -> None:
            self._service.files().delete(fileId=file_id, supportsAllDrives=True).execute()

        if permanently:
            await run_with_timeout(_delete, timeout_type="general", wrap_errors=False)
            return {"deleted": True, "permanent": True}
        else:
            await run_with_timeout(_trash, timeout_type="general", wrap_errors=False)
            return {"trashed": True}

    async def export_file(
        self,
        file_id: str,
        export_format: str,
        dest_path: str | None = None,
        as_base64_if_small: bool = True,
        size_limit_mb: int = 10,
    ) -> dict[str, Any]:
        """
        Export a Google Workspace document to a specified format.

        Supported export_format values: 'pdf', 'docx', 'txt', 'csv'.
        - 'docx' and 'txt' are only supported for Google Docs.
        - 'csv' is only supported for Google Sheets (first sheet).
        - 'pdf' is supported for Docs, Sheets, and Slides.
        """
        from googleapiclient.http import MediaIoBaseDownload

        format_map = {
            "pdf": "application/pdf",
            "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "txt": "text/plain",
            "csv": "text/csv",
        }
        export_format_l = (export_format or "").strip().lower()
        if export_format_l not in format_map:
            raise ValueError("export_format must be one of: pdf, docx, txt, csv")

        # Inspect file mime to validate export compatibility
        def _get_meta() -> dict[str, Any]:
            return (
                self._service.files()
                .get(
                    fileId=file_id,
                    fields="id,name,mimeType,size,webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )

        meta = await run_with_timeout(_get_meta, timeout_type="general", wrap_errors=False)
        src_mime = meta.get("mimeType", "")
        is_docs = src_mime == "application/vnd.google-apps.document"
        is_sheets = src_mime == "application/vnd.google-apps.spreadsheet"
        is_slides = src_mime == "application/vnd.google-apps.presentation"

        # Validate export support
        if export_format_l in ("docx", "txt") and not is_docs:
            raise ValueError("docx/txt export is only supported for Google Docs")
        if export_format_l == "csv" and not is_sheets:
            raise ValueError("csv export is only supported for Google Sheets")
        if export_format_l == "pdf" and not (is_docs or is_sheets or is_slides):
            raise ValueError("pdf export is only supported for Google Docs/Sheets/Slides")

        export_mime = format_map[export_format_l]

        def _export_to_bytes() -> bytes:
            buf = io.BytesIO()
            request = self._service.files().export_media(fileId=file_id, mimeType=export_mime)
            downloader = MediaIoBaseDownload(buf, request)
            done = False
            while not done:
                status, done = downloader.next_chunk()
            return buf.getvalue()

        if dest_path:
            data = await run_with_timeout(_export_to_bytes, timeout_type="general", wrap_errors=False)
            with open(dest_path, "wb") as f:
                f.write(data)
            return {
                "file": meta,
                "saved_to": dest_path,
                "export_format": export_format_l,
            }

        # No dest_path; return base64 for small files
        if as_base64_if_small:
            size = int(meta.get("size")) if meta.get("size") else 0
            if size == 0:
                # size often absent for Google Docs; allow inline up to size_limit
                pass
            if size <= size_limit_mb * 1024 * 1024:
                data = await run_with_timeout(_export_to_bytes, timeout_type="general", wrap_errors=False)
                return {
                    "file": meta,
                    "content_base64": base64.b64encode(data).decode("utf-8"),
                    "export_format": export_format_l,
                }

        raise ValueError("Export too large for inline return; provide dest_path to save to disk")


@client(name="gdrive")
class GDriveClientSingleton(BaseClientSingleton[GDriveClient]):
    def __init__(self):
        super().__init__(GDriveClient, name="gdrive")

    async def _initialize(self) -> None:
        try:
            logger.info("Initializing GDrive client...")
            self._instance = GDriveClient()
            self._is_initialized = True
            logger.info("GDrive client initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize GDrive client: {e}", exc_info=True)
            self._instance = None


async def get_gdrive_client() -> GDriveClient | None:
    from framework.base_client import get_client

    return await get_client("gdrive")


__all__ = ["get_gdrive_client", "GDriveClient"]
