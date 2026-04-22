"""`client.attachments.*` — file uploads scoped to an agent or tenant-wide."""

from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO

from agentflow.models import Attachment, AttachmentListPage
from agentflow.resources._base import AsyncResource


def _attachment_path(file_id: str | None, agent: str | None, suffix: str = "") -> str:
    """Build the attachments URL for tenant-wide vs. agent-scoped variants."""
    base = "/api/v1/attachments" if agent is None else f"/api/v1/agents/{agent}/attachments"
    if file_id is not None:
        base = f"{base}/{file_id}"
    return base + suffix


class AsyncAttachmentsResource(AsyncResource):
    async def upload(
        self,
        *,
        file: BinaryIO | bytes | Path,
        conversation_id: str,
        filename: str | None = None,
        agent: str | None = None,
    ) -> Attachment:
        """Upload an attachment. `conversation_id` is required by the server."""
        files: dict[str, tuple[str, BinaryIO | bytes, str]]
        opened_handle: BinaryIO | None = None
        try:
            if isinstance(file, Path):
                opened_handle = file.open("rb")
                payload_name = filename or file.name
                files = {"file": (payload_name, opened_handle, "application/octet-stream")}
            elif isinstance(file, (bytes, bytearray)):
                if not filename:
                    raise ValueError("`filename` is required when uploading raw bytes")
                files = {"file": (filename, bytes(file), "application/octet-stream")}
            else:
                payload_name = filename or getattr(file, "name", None) or "upload"
                files = {"file": (str(payload_name), file, "application/octet-stream")}

            response = await self._transport.post_multipart(
                _attachment_path(None, agent),
                files=files,
                data={"conversation_id": conversation_id},
            )
            return Attachment.model_validate(response)
        finally:
            if opened_handle is not None:
                opened_handle.close()

    async def list(
        self,
        *,
        agent: str | None = None,
        conversation_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> AttachmentListPage:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if conversation_id is not None:
            params["conversation_id"] = conversation_id
        data = await self._transport.get_json(_attachment_path(None, agent), params=params)
        return AttachmentListPage.model_validate(data)

    async def retrieve(self, file_id: str, *, agent: str | None = None) -> Attachment:
        data = await self._transport.get_json(_attachment_path(file_id, agent))
        return Attachment.model_validate(data)

    async def content(self, file_id: str, *, agent: str | None = None) -> dict[str, Any]:
        return await self._transport.get_json(_attachment_path(file_id, agent, "/content"))

    async def download(self, file_id: str, *, agent: str | None = None) -> bytes:
        response = await self._transport.request("GET", _attachment_path(file_id, agent, "/download"))
        return response.content

    async def delete(self, file_id: str, *, agent: str | None = None) -> None:
        await self._transport.request("DELETE", _attachment_path(file_id, agent))


__all__ = ["AsyncAttachmentsResource"]
