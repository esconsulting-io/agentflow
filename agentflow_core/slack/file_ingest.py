"""Inbound Slack file ingestion helpers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
import inspect
from pathlib import Path
import re
import tempfile
from typing import Any

from agentflow_core.attachment_policy import MAX_ATTACHMENT_FILE_SIZE_BYTES
from agentflow_core.attachments.ingestion import attachment_temp_path, ingest_file
from agentflow_core.models.enums import FileType
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.validation import is_unpadded_str

SLACK_API_BASE_URL = "https://slack.com/api"
SLACK_FILE_SOURCE = "slack"

_PRIVATE_SLACK_URL_RE = re.compile(r"https://files\.slack\.com/[^\s,'\")]+", re.IGNORECASE)
_SLACK_URL_KEYS_RE = re.compile(
    r"\b(url_private(?:_download)?|permalink|thumb_[a-z0-9_]+)\s*[:=]\s*[^,\s;&]+",
    re.IGNORECASE,
)

_MIME_EXTENSION_MAP = {
    "application/json": ".json",
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "text/csv": ".csv",
    "text/html": ".html",
    "text/markdown": ".md",
    "text/plain": ".txt",
}

_SLACK_FILETYPE_EXTENSION_MAP = {
    "csv": ".csv",
    "docx": ".docx",
    "html": ".html",
    "javascript": ".txt",
    "jpg": ".jpg",
    "jpeg": ".jpeg",
    "json": ".json",
    "markdown": ".md",
    "pdf": ".pdf",
    "png": ".png",
    "text": ".txt",
    "webp": ".webp",
    "xlsx": ".xlsx",
}

_PROVENANCE_KEYS = (
    "id",
    "created",
    "filetype",
    "mimetype",
    "mode",
    "name",
    "pretty_type",
    "size",
    "team",
    "title",
    "updated",
    "user",
    "user_team",
)


class SlackFileIngestError(ValueError):
    """Raised when a Slack file cannot be safely ingested."""


@dataclass(frozen=True, slots=True)
class SlackFileMetadata:
    slack_file_id: str
    filename: str
    download_url: str
    size: int
    extension: str
    provenance: dict[str, Any]


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _redact_diagnostic(value: Any) -> str:
    text = redact_text(str(value), max_chars=500)
    text = _PRIVATE_SLACK_URL_RE.sub("[REDACTED_SLACK_FILE_URL]", text)
    return _SLACK_URL_KEYS_RE.sub(r"\1=[REDACTED]", text)


def _auth_headers(bearer_token: str | None) -> dict[str, str]:
    if bearer_token is None:
        return {}
    token = bearer_token.strip()
    if not token:
        raise SlackFileIngestError("Slack bearer token cannot be blank when provided")
    return {"Authorization": f"Bearer {token}"}


def _status_code(response: Any) -> int | None:
    value = getattr(response, "status_code", None)
    if value is None:
        value = getattr(response, "status", None)
    return value if isinstance(value, int) else None


async def _response_json(response: Any) -> dict[str, Any]:
    status = _status_code(response)
    if status is not None and status >= 400:
        raise SlackFileIngestError(f"Slack files.info failed with HTTP status {status}")
    json_method = getattr(response, "json", None)
    if not callable(json_method):
        raise SlackFileIngestError("Slack files.info response is missing a JSON body")
    payload = await _maybe_await(json_method())
    if not isinstance(payload, dict):
        raise SlackFileIngestError("Slack files.info response is malformed")
    return payload


async def _read_response_bytes(response: Any, *, max_size_bytes: int) -> bytes:
    status = _status_code(response)
    if status is not None and status >= 400:
        raise SlackFileIngestError(f"Slack file download failed with HTTP status {status}")

    header_get = getattr(getattr(response, "headers", {}), "get", None)
    if callable(header_get):
        # The response is an untyped Slack SDK/httpx object; its header value is whatever that client returns.
        content_length: Any = header_get("content-length") or header_get("Content-Length")
        if content_length:
            try:
                declared_size = int(content_length)
            except ValueError:
                declared_size = None
            if declared_size is not None and declared_size > max_size_bytes:
                raise SlackFileIngestError(f"Slack file download exceeds {max_size_bytes} bytes before streaming")

    chunks: list[bytes] = []
    total = 0
    aiter_bytes = getattr(response, "aiter_bytes", None)
    if callable(aiter_bytes):
        byte_stream = aiter_bytes()
        if isinstance(byte_stream, AsyncIterable):
            async for chunk in byte_stream:
                total += len(chunk)
                if total > max_size_bytes:
                    raise SlackFileIngestError(f"Slack file download exceeds {max_size_bytes} bytes")
                chunks.append(chunk)
            return b"".join(chunks)

    read = getattr(response, "read", None)
    if callable(read):
        content = await _maybe_await(read())
    else:
        content = getattr(response, "content", None)
    if not isinstance(content, bytes):
        raise SlackFileIngestError("Slack file download response is missing bytes")
    if len(content) > max_size_bytes:
        raise SlackFileIngestError(f"Slack file download exceeds {max_size_bytes} bytes")
    return content


async def _session_get_json(
    session: Any,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, str],
) -> dict[str, Any]:
    try:
        request = session.get(url, headers=headers, params=params)
        if hasattr(request, "__aenter__"):
            async with request as entered:
                return await _response_json(entered)
        response = await _maybe_await(request)
        if hasattr(response, "__aenter__"):
            async with response as entered:
                return await _response_json(entered)
        return await _response_json(response)
    except SlackFileIngestError:
        raise
    except Exception as exc:
        raise SlackFileIngestError(f"Slack files.info request failed: {_redact_diagnostic(exc)}") from exc


async def _session_get_bytes(
    session: Any,
    url: str,
    *,
    headers: dict[str, str],
    max_size_bytes: int,
) -> bytes:
    try:
        request = session.get(url, headers=headers)
        if hasattr(request, "__aenter__"):
            async with request as entered:
                return await _read_response_bytes(entered, max_size_bytes=max_size_bytes)
        response = await _maybe_await(request)
        if hasattr(response, "__aenter__"):
            async with response as entered:
                return await _read_response_bytes(entered, max_size_bytes=max_size_bytes)
        return await _read_response_bytes(response, max_size_bytes=max_size_bytes)
    except SlackFileIngestError:
        raise
    except Exception as exc:
        raise SlackFileIngestError(f"Slack file download failed: {_redact_diagnostic(exc)}") from exc


async def _files_info_payload(
    *,
    slack_file_id: str,
    client: Any | None,
    session: Any | None,
    bearer_token: str | None,
    api_base_url: str,
) -> dict[str, Any]:
    if client is not None and callable(getattr(client, "files_info", None)):
        try:
            payload = await _maybe_await(client.files_info(file=slack_file_id))
        except Exception as exc:
            raise SlackFileIngestError(f"Slack files.info request failed: {_redact_diagnostic(exc)}") from exc
        if not isinstance(payload, dict) and isinstance(getattr(payload, "data", None), dict):
            payload = payload.data
        if not isinstance(payload, dict):
            raise SlackFileIngestError("Slack files.info response is malformed")
        return payload

    http_session = session or client
    if http_session is None or not callable(getattr(http_session, "get", None)):
        raise SlackFileIngestError("A Slack client or HTTP session with get() is required")

    return await _session_get_json(
        http_session,
        f"{api_base_url.rstrip('/')}/files.info",
        headers=_auth_headers(bearer_token),
        params={"file": slack_file_id},
    )


def _safe_filename(value: Any, *, fallback: str) -> str:
    candidate = str(value or "").strip() or fallback
    filename = Path(candidate).name.strip()
    if not filename or filename in {".", ".."}:
        return fallback
    return filename


def _extension_from_metadata(file_info: dict[str, Any], filename: str) -> str:
    suffix = Path(filename).suffix.lower()
    if FileType.is_supported(suffix):
        return suffix

    mimetype = str(file_info.get("mimetype") or "").lower().split(";", 1)[0]
    if mimetype in _MIME_EXTENSION_MAP:
        return _MIME_EXTENSION_MAP[mimetype]

    filetype = str(file_info.get("filetype") or "").lower()
    if filetype in _SLACK_FILETYPE_EXTENSION_MAP:
        return _SLACK_FILETYPE_EXTENSION_MAP[filetype]

    return suffix


def _provenance_from_metadata(file_info: dict[str, Any]) -> dict[str, Any]:
    provenance: dict[str, Any] = {"provider": "slack"}
    for key in _PROVENANCE_KEYS:
        value = file_info.get(key)
        if value is None:
            continue
        if key == "id":
            provenance["slack_file_id"] = str(value)
        elif key in {"team", "user", "user_team"}:
            provenance[f"{key}_id"] = str(value)
        elif isinstance(value, str | int | float | bool):
            provenance[key] = value
    return provenance


def _normalize_slack_file_id(slack_file_id: str) -> str:
    if not isinstance(slack_file_id, str) or not slack_file_id:
        raise SlackFileIngestError("slack_file_id is required")
    if not is_unpadded_str(slack_file_id):
        raise SlackFileIngestError("slack_file_id cannot include leading or trailing whitespace")
    return slack_file_id


def _metadata_from_files_info(
    payload: dict[str, Any],
    *,
    expected_file_id: str,
    max_size_bytes: int,
) -> SlackFileMetadata:
    if payload.get("ok") is False:
        error = payload.get("error") or "unknown_error"
        raise SlackFileIngestError(f"Slack files.info failed: {_redact_diagnostic(error)}")

    file_info = payload.get("file")
    if not isinstance(file_info, dict):
        raise SlackFileIngestError("Slack files.info response did not include file metadata")

    slack_file_id = str(file_info.get("id") or "").strip()
    if not slack_file_id:
        raise SlackFileIngestError("Slack file metadata is missing id")
    if slack_file_id != expected_file_id:
        raise SlackFileIngestError("Slack files.info returned metadata for a different file")

    raw_size = file_info.get("size")
    if isinstance(raw_size, bool) or not isinstance(raw_size, int):
        raise SlackFileIngestError("Slack file metadata is missing size")
    if raw_size < 0:
        raise SlackFileIngestError("Slack file metadata has invalid size")
    if raw_size > max_size_bytes:
        raise SlackFileIngestError(f"Slack file {slack_file_id} is too large: {raw_size} bytes")

    filename = _safe_filename(file_info.get("name") or file_info.get("title"), fallback=f"{slack_file_id}.txt")
    extension = _extension_from_metadata(file_info, filename)
    if not FileType.is_supported(extension):
        raise SlackFileIngestError(f"Unsupported Slack file type: {extension or 'unknown'}")
    if not Path(filename).suffix:
        filename = f"{filename}{extension}"

    download_url = file_info.get("url_private_download") or file_info.get("url_private")
    if not isinstance(download_url, str) or not download_url.startswith("https://"):
        raise SlackFileIngestError("Slack file metadata did not include an authenticated download URL")

    return SlackFileMetadata(
        slack_file_id=slack_file_id,
        filename=filename,
        download_url=download_url,
        size=raw_size,
        extension=extension,
        provenance=_provenance_from_metadata(file_info),
    )


async def fetch_slack_file_metadata(
    slack_file_id: str,
    *,
    client: Any | None = None,
    session: Any | None = None,
    bearer_token: str | None = None,
    max_size_bytes: int = MAX_ATTACHMENT_FILE_SIZE_BYTES,
    api_base_url: str = SLACK_API_BASE_URL,
) -> SlackFileMetadata:
    """Fetch and validate Slack ``files.info`` metadata."""
    normalized_file_id = _normalize_slack_file_id(slack_file_id)
    payload = await _files_info_payload(
        slack_file_id=normalized_file_id,
        client=client,
        session=session,
        bearer_token=bearer_token,
        api_base_url=api_base_url,
    )
    return _metadata_from_files_info(payload, expected_file_id=normalized_file_id, max_size_bytes=max_size_bytes)


async def download_slack_file_to_path(
    metadata: SlackFileMetadata,
    destination: Path,
    *,
    session: Any,
    bearer_token: str | None = None,
    max_size_bytes: int = MAX_ATTACHMENT_FILE_SIZE_BYTES,
) -> None:
    """Download a Slack private file URL to ``destination`` using injected auth."""
    content = await _session_get_bytes(
        session,
        metadata.download_url,
        headers=_auth_headers(bearer_token),
        max_size_bytes=max_size_bytes,
    )
    await asyncio.to_thread(destination.write_bytes, content)


async def ingest_slack_file(
    slack_file_id: str,
    *,
    agent_id: str,
    conversation_id: str | None,
    tenant: str,
    uploaded_by_user_id: str | None = None,
    client: Any | None = None,
    session: Any | None = None,
    bearer_token: str | None = None,
    max_size_bytes: int = MAX_ATTACHMENT_FILE_SIZE_BYTES,
    api_base_url: str = SLACK_API_BASE_URL,
    ingest_file_fn: Callable[..., Awaitable[dict[str, Any]]] = ingest_file,
) -> dict[str, Any]:
    """Fetch a Slack file, store it temporarily, and pass it through attachment ingestion.

    Private Slack URLs are used only for the authenticated download. Persisted
    attachment provenance is an allowlisted metadata subset and intentionally
    excludes private URLs, permalinks, thumbnails, cookies, and tokens.
    """
    metadata = await fetch_slack_file_metadata(
        slack_file_id,
        client=client,
        session=session,
        bearer_token=bearer_token,
        max_size_bytes=max_size_bytes,
        api_base_url=api_base_url,
    )
    download_session = session or client
    if download_session is None or not callable(getattr(download_session, "get", None)):
        raise SlackFileIngestError("An HTTP session with get() is required to download Slack files")

    with tempfile.TemporaryDirectory(prefix="agentflow_slack_file_") as temp_dir:
        temp_path = attachment_temp_path(temp_dir, metadata.filename)
        await download_slack_file_to_path(
            metadata,
            temp_path,
            session=download_session,
            bearer_token=bearer_token,
            max_size_bytes=max_size_bytes,
        )
        return await ingest_file_fn(
            file_path=str(temp_path),
            original_filename=metadata.filename,
            agent_id=agent_id,
            conversation_id=conversation_id,
            tenant=tenant,
            uploaded_by_user_id=uploaded_by_user_id,
            source=SLACK_FILE_SOURCE,
            source_metadata=metadata.provenance,
        )
