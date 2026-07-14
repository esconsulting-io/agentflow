"""
Email Tools

GraphQL-based tools for email search, detail, threads, inbox management, and sending.
"""

import base64
import binascii
import logging
from pathlib import Path
import re
import tempfile
from typing import Annotated, Any, Literal

from bs4 import BeautifulSoup
import httpx
from pydantic import Field

from framework.attachments import resolve_file_attachments
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.email_graphql import SEND_EMAIL_MUTATION
from framework.email_threading import email_references, email_rfc_message_id, reply_threading_from_email
from framework.exceptions import ToolError
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import (
    EMAIL_PATTERN as _EMAIL_PATTERN,
    EMAIL_RE,
    EmailAddress,
    require_iso_datetime_tz,
    validate_exact_string,
    validate_integer_range,
    validate_non_empty_string,
)

EMAILS_AGENT_NAME = "EmailsAgent"

logger = logging.getLogger(__name__)

MessageDirection = Literal["INBOUND", "OUTBOUND"]
EmailAction = Literal["mark_read", "mark_unread", "star", "unstar", "trash", "restore"]
EMAIL_PATTERN = _EMAIL_PATTERN
MAX_EMAIL_SEARCH_LIMIT = 100
MAX_EMAIL_THREAD_LIMIT = 50
MAX_EMAIL_LOOKBACK_DAYS = 365
MAX_EMAIL_OFFSET = 5000
MAX_EMAIL_THREAD_OFFSET = 100
MAX_EMAIL_FILTER_IDS = 100
MAX_EMAIL_ATTACHMENTS = 25
MAX_EMAIL_ID_CHARS = 512
MAX_EMAIL_RECIPIENTS_CHARS = 2048
MAX_EMAIL_THREAD_SCAN = 500
MAX_EMAIL_ATTACHMENT_BYTES = 2 * 1024 * 1024
MAX_EMAIL_ATTACHMENT_TEXT_CHARS = 12_000
MAX_EMAIL_BODY_CHARS = 50_000
EmailSearchLimit = Annotated[int, Field(ge=1, le=MAX_EMAIL_SEARCH_LIMIT)]
EmailThreadLimit = Annotated[int, Field(ge=1, le=MAX_EMAIL_THREAD_LIMIT)]
EmailLookbackDays = Annotated[int, Field(ge=1, le=MAX_EMAIL_LOOKBACK_DAYS)]
EmailOffset = Annotated[int, Field(ge=0, le=MAX_EMAIL_OFFSET)]
EmailThreadOffset = Annotated[int, Field(ge=0, le=MAX_EMAIL_THREAD_OFFSET)]
EmailId = Annotated[str, Field(min_length=1, max_length=MAX_EMAIL_ID_CHARS)]
EmailIdList = Annotated[list[EmailId], Field(min_length=1, max_length=MAX_EMAIL_FILTER_IDS)]
EmailAttachmentIdList = Annotated[list[EmailId], Field(min_length=1, max_length=MAX_EMAIL_ATTACHMENTS)]
EmailAttachmentTextChars = Annotated[int, Field(ge=1, le=MAX_EMAIL_ATTACHMENT_TEXT_CHARS)]
EmailRecipientString = Annotated[
    str,
    Field(
        max_length=MAX_EMAIL_RECIPIENTS_CHARS,
        description="One or more email addresses separated by commas, with an optional single space after each comma.",
    ),
]
EmailBodyChars = Annotated[int, Field(ge=1, le=MAX_EMAIL_BODY_CHARS)]


def _same_thread_reply_goal_wait(thread_id: str) -> dict[str, Any]:
    event_filter = {
        "filters": [
            {"field": "direction", "operator": "eq", "value": "INBOUND"},
            {"field": "threadId", "operator": "eq", "value": thread_id},
        ]
    }
    return {
        "kind": "same_thread_email_reply",
        "event_id": "mail.email_received",
        "event_filter": event_filter,
        "catalog_lookup": {
            "tool": "list_goal_wait_events",
            "event_id": "mail.email_received",
        },
        "wait_for_any_branch": {
            "id": "reply_received",
            "label": "Inbound reply on this email thread",
            "wait_type": "event",
            "event_id": "mail.email_received",
            "event_filter": event_filter,
        },
        "contract": (
            "Use this branch for same-thread reply waits. Keep direction=INBOUND exactly. Do not add sender, body, "
            "token, or subject filters unless list_goal_wait_events exposes those exact wait_filter_fields for "
            "mail.email_received."
        ),
    }


# ---------------------------------------------------------------------------
# GraphQL Queries
# ---------------------------------------------------------------------------

FETCH_EMAILS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      threadId
      from { email }
      to { email }
      cc { email }
      bcc { email }
      subject
      direction
      messageTimestamp
      preview
    }
    pagination { total offset limit }
  }
}
"""

FETCH_THREAD_EMAILS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      threadId
      from { email }
      to { email }
      cc { email }
      subject
      direction
      messageTimestamp
      bodyS3Key
      preview
      hasAttachments
      attachments { id providerAttachmentId fileName contentType sizeBytes isInline contentId }
    }
    pagination { total offset limit }
  }
}
"""

SEARCH_EMAIL_BY_ID_QUERY = """
query SearchEmailById($input: SynclyEmailSearchInput!, $includeBody: Boolean!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId subject messageId direction messageTimestamp threadId bodyS3Key source
      headers { name value }
      body @include(if: $includeBody)
      from { email }
      to { email }
      cc { email }
      bcc { email }
      preview
      hasAttachments
      attachments { id providerAttachmentId fileName contentType sizeBytes isInline contentId }
      accounts { accountId accountName }
    }
  }
}
"""

OPEN_EMAIL_ATTACHMENT_QUERY = """
query OpenEmailAttachment($attachmentId: ID!) {
  openEmailAttachment(attachmentId: $attachmentId) {
    url
    expiresAt
    cached
  }
}
"""


# ---------------------------------------------------------------------------
# GraphQL Mutations
# ---------------------------------------------------------------------------

TOGGLE_EMAIL_STAR_MUTATION = """
mutation ToggleEmailStar($input: ToggleEmailStarInput!) {
  toggleEmailStar(input: $input) {
    success
    messageId
    starred
    message
  }
}
"""

TOGGLE_EMAIL_READ_MUTATION = """
mutation ToggleEmailRead($input: ToggleEmailReadInput!) {
  toggleEmailRead(input: $input) {
    success
    messageId
    unread
    message
  }
}
"""

TRASH_EMAIL_MUTATION = """
mutation TrashEmail($input: TrashEmailInput!) {
  trashEmail(input: $input) {
    success
    messageId
    message
  }
}
"""

RESTORE_EMAIL_MUTATION = """
mutation RestoreEmail($input: RestoreEmailInput!) {
  restoreEmail(input: $input) {
    success
    messageId
    message
  }
}
"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _recipient_emails(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    emails: list[str] = []
    for recipient in value:
        if isinstance(recipient, dict):
            email = recipient.get("email")
            if isinstance(email, str) and email.strip():
                emails.append(email.strip())
    return emails


def _validate_optional_id(value: Any, *, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    return validate_exact_string(
        value,
        field_name=field_name,
        tool_name=tool_name,
        max_length=MAX_EMAIL_ID_CHARS,
    )


def _validate_email_address(value: Any, *, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    if value != value.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    if not EMAIL_RE.fullmatch(value):
        raise ToolError(f"{field_name} contains an invalid email address: {value}", tool_name=tool_name)
    return value


def _validate_optional_email_address(value: Any, *, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    return _validate_email_address(value, field_name=field_name, tool_name=tool_name)


def _validate_email_recipients(value: Any, *, field_name: str, tool_name: str, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ToolError(f"{field_name} is required", tool_name=tool_name)
        return None
    if not isinstance(value, str):
        raise ToolError(f"{field_name} must be a comma-separated string of email addresses", tool_name=tool_name)
    if len(value) > MAX_EMAIL_RECIPIENTS_CHARS:
        raise ToolError(f"{field_name} cannot exceed {MAX_EMAIL_RECIPIENTS_CHARS} characters", tool_name=tool_name)
    if not value:
        if required:
            raise ToolError(f"{field_name} is required", tool_name=tool_name)
        return None
    if value != value.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    emails: list[str] = []
    for index, raw_email in enumerate(value.split(",")):
        email = raw_email
        if index > 0 and email.startswith(" "):
            email = email[1:]
        if not email:
            raise ToolError(f"{field_name} contains an empty email address", tool_name=tool_name)
        if email != email.strip():
            raise ToolError(
                f"{field_name} must separate email addresses with commas and at most one following space",
                tool_name=tool_name,
            )
        _validate_email_address(email, field_name=f"{field_name}[]", tool_name=tool_name)
        emails.append(email)
    seen: set[str] = set()
    for email in emails:
        dedupe_key = email.lower()
        if dedupe_key in seen:
            raise ToolError(f"{field_name} contains duplicate email address `{email}`", tool_name=tool_name)
        seen.add(dedupe_key)
    return value


def _validate_string_list(
    values: list[str] | None,
    *,
    field_name: str,
    tool_name: str,
    max_count: int = MAX_EMAIL_FILTER_IDS,
) -> list[str] | None:
    if values is None:
        return None
    if not isinstance(values, list):
        raise ToolError(f"{field_name} must be a list of strings", tool_name=tool_name)
    if len(values) == 0:
        raise ToolError(f"{field_name} cannot be empty", tool_name=tool_name)
    if len(values) > max_count:
        raise ToolError(f"{field_name} cannot include more than {max_count} values", tool_name=tool_name)

    validated: list[str] = []
    seen: set[str] = set()
    for value in values:
        candidate = validate_exact_string(
            value,
            field_name=f"{field_name}[]",
            tool_name=tool_name,
            max_length=MAX_EMAIL_ID_CHARS,
        )
        if candidate in seen:
            raise ToolError(f"{field_name} contains duplicate value `{candidate}`", tool_name=tool_name)
        seen.add(candidate)
        validated.append(candidate)
    return validated


def _validate_attachment_ids(attachments: list[str] | None, *, tool_name: str) -> list[str]:
    if attachments is None:
        return []
    if not isinstance(attachments, list):
        raise ToolError("attachments must be a list of file_id strings", tool_name=tool_name)
    if not attachments:
        raise ToolError("attachments must include at least one file ID", tool_name=tool_name)
    if len(attachments) > MAX_EMAIL_ATTACHMENTS:
        raise ToolError(f"attachments cannot include more than {MAX_EMAIL_ATTACHMENTS} files", tool_name=tool_name)

    validated: list[str] = []
    seen: set[str] = set()
    for attachment in attachments:
        file_id = validate_exact_string(
            attachment,
            field_name="attachments[]",
            tool_name=tool_name,
            max_length=MAX_EMAIL_ID_CHARS,
        )
        if file_id in seen:
            raise ToolError(f"attachments contains duplicate file ID `{file_id}`", tool_name=tool_name)
        seen.add(file_id)
        validated.append(file_id)
    return validated


def _prune_empty(value: Any, *, preserve_empty_keys: set[str] | None = None) -> Any:
    if isinstance(value, dict):
        pruned: dict[str, Any] = {}
        for key, item in value.items():
            cleaned = _prune_empty(item, preserve_empty_keys=preserve_empty_keys)
            if preserve_empty_keys and key in preserve_empty_keys and isinstance(cleaned, list) and len(cleaned) == 0:
                pruned[key] = cleaned
                continue
            if cleaned is None:
                continue
            if isinstance(cleaned, str) and cleaned == "":
                continue
            if isinstance(cleaned, (list, dict)) and len(cleaned) == 0:
                continue
            pruned[key] = cleaned
        return pruned
    if isinstance(value, list):
        pruned_list = [_prune_empty(item, preserve_empty_keys=preserve_empty_keys) for item in value]
        return [item for item in pruned_list if item is not None]
    return value


_WHITESPACE_RE = re.compile(r"\s+")
_MAX_BODY_CHARS = 4000
_TEXT_ATTACHMENT_TYPES = {
    "application/csv",
    "application/json",
    "application/ld+json",
    "application/rtf",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/xml",
    "application/x-ndjson",
    "application/pdf",
    "text/calendar",
}
_PARSER_SUFFIX_BY_CONTENT_TYPE = {
    "application/csv": ".csv",
    "application/json": ".json",
    "application/ld+json": ".json",
    "application/pdf": ".pdf",
    "application/vnd.ms-excel": ".xlsx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/csv": ".csv",
    "text/html": ".html",
    "text/markdown": ".md",
    "text/plain": ".txt",
}
_TEXT_ATTACHMENT_EXTENSIONS = (".csv", ".htm", ".html", ".ics", ".json", ".md", ".rtf", ".txt", ".xml")
_IMAGE_ATTACHMENT_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def html_to_plain_text(html: str, max_chars: int = _MAX_BODY_CHARS) -> str:
    """Convert an HTML email body to plain text for prompt/LLM inclusion.

    Inject newlines at ``<br>`` and paragraph boundaries before parsing so
    email structure survives BeautifulSoup text extraction. Other block tags use
    the parser's space separator, which keeps list/table items readable while
    avoiding over-inserting newlines for every nested element. This preserves
    common email paragraphs like ``<p>First</p><p>Second</p>`` as blank-line
    separated text, keeps explicit line breaks inside signatures/lists, and
    keeps inline runs like ``<p>Please <b>confirm</b> the meeting</p>`` on one
    line. Whitespace is then cleaned up: space runs collapse, spaces around
    newlines are trimmed, and blank-line runs are capped at one.
    ``max_chars=0`` disables the length cap.
    """
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"</p>\s*<p[^>]*>", "\n\n", text, flags=re.IGNORECASE)
    text = BeautifulSoup(text, "html.parser").get_text(separator=" ", strip=True)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "..."
    return text


def _cap_email_body(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "...", True


def _compact_email(
    email: dict[str, Any],
    include_body: bool = False,
    *,
    max_body_chars: int = _MAX_BODY_CHARS,
) -> dict[str, Any]:
    provider_message_id = email.get("messageId")
    rfc_message_id = email_rfc_message_id(email)
    references = email_references(email)
    compact: dict[str, Any] = {
        "email_id": email.get("emailId"),
        "message_id": provider_message_id,
        "provider_message_id": provider_message_id,
        "rfc_message_id": rfc_message_id,
        "references": references,
        "thread_id": email.get("threadId"),
        "source": email.get("source"),
        "subject": email.get("subject"),
        "from": _recipient_emails(email.get("from")),
        "to": _recipient_emails(email.get("to")),
        "cc": _recipient_emails(email.get("cc")),
        "bcc": _recipient_emails(email.get("bcc")),
        "direction": email.get("direction"),
        "timestamp": email.get("messageTimestamp"),
        "preview": email.get("preview"),
    }
    headers = email.get("headers")
    if isinstance(headers, list) and headers:
        compact["headers"] = [
            {"name": header.get("name"), "value": header.get("value")} for header in headers if isinstance(header, dict)
        ]
    if include_body:
        raw_body = email.get("body")
        if isinstance(raw_body, str) and raw_body.strip():
            plain_body = html_to_plain_text(raw_body, max_chars=0)
            body, truncated = _cap_email_body(plain_body, max_chars=max_body_chars)
            compact["body"] = body
            compact["body_char_count"] = len(raw_body)
            compact["body_truncated"] = truncated
            compact["body_char_limit"] = max_body_chars
        accounts = email.get("accounts")
        if isinstance(accounts, list) and accounts:
            compact["account"] = accounts[0].get("accountName", "")
    attachments = email.get("attachments")
    if isinstance(attachments, list) and attachments:
        compact["attachments"] = [
            {
                k: v
                for k, v in {
                    "attachment_id": attachment.get("id"),
                    "provider_attachment_id": attachment.get("providerAttachmentId"),
                    "name": attachment.get("fileName"),
                    "content_type": attachment.get("contentType"),
                    "size_bytes": attachment.get("sizeBytes"),
                    "is_inline": attachment.get("isInline"),
                    "content_id": attachment.get("contentId"),
                }.items()
                if v is not None
            }
            for attachment in attachments
            if isinstance(attachment, dict)
        ]
    elif email.get("hasAttachments") is not None:
        compact["has_attachments"] = bool(email.get("hasAttachments"))
    return _prune_empty(compact, preserve_empty_keys={"from", "to", "cc"})


def _compact_thread(thread: dict[str, Any]) -> dict[str, Any]:
    raw_emails = thread.get("emails")
    emails = raw_emails if isinstance(raw_emails, list) else []
    return _prune_empty(
        {
            "thread_id": thread.get("id"),
            "email_count": thread.get("numberOfEmails"),
            "last_email_timestamp": thread.get("lastEmailTimestamp"),
            "emails": [_compact_email(email, include_body=False) for email in emails if isinstance(email, dict)],
        }
    )


async def _fetch_email_detail(
    email_id: str,
    *,
    include_body: bool = True,
    tool_name: str = "get_email",
) -> dict[str, Any]:
    email_id = validate_exact_string(
        email_id,
        field_name="email_id",
        tool_name=tool_name,
        max_length=MAX_EMAIL_ID_CHARS,
    )
    data = await execute_graphql(
        "SearchEmailById",
        SEARCH_EMAIL_BY_ID_QUERY,
        {"input": {"filters": {"ids": {"values": [email_id]}}, "limit": 1}, "includeBody": include_body},
        tool_name=tool_name,
    )
    payload = data.get("searchSynclyEmails", {}) if isinstance(data, dict) else {}
    results = payload.get("data") or []
    if not results:
        raise ToolError(f"Email not found: {email_id}", tool_name=tool_name)
    email = results[0]

    return email


def _decode_data_url(url: str, *, tool_name: str) -> tuple[str, bytes] | None:
    if not url.startswith("data:"):
        return None
    header, separator, encoded = url.partition(",")
    if not separator or ";base64" not in header:
        raise ToolError("Email attachment content is not a base64 data URL", tool_name=tool_name)
    content_type = header[5:].split(";", 1)[0] or "application/octet-stream"
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ToolError("Email attachment content is not valid base64", tool_name=tool_name) from exc
    if len(content) > MAX_EMAIL_ATTACHMENT_BYTES:
        raise ToolError(
            f"Email attachment exceeds {MAX_EMAIL_ATTACHMENT_BYTES} bytes",
            tool_name=tool_name,
        )
    return content_type, content


async def _download_attachment_url(url: str, *, tool_name: str) -> tuple[str, bytes]:
    if not url.startswith("https://"):
        raise ToolError("Email attachment URL is not readable by this tool", tool_name=tool_name)

    chunks: list[bytes] = []
    total = 0
    timeout = httpx.Timeout(15.0, connect=5.0)
    async with (
        httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client,
        client.stream(
            "GET",
            url,
        ) as response,
    ):
        if response.status_code >= 400:
            raise ToolError(
                f"Email attachment download failed with status {response.status_code}",
                tool_name=tool_name,
            )
        content_type = response.headers.get("content-type", "application/octet-stream").split(";", 1)[0]
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > MAX_EMAIL_ATTACHMENT_BYTES:
                raise ToolError(
                    f"Email attachment exceeds {MAX_EMAIL_ATTACHMENT_BYTES} bytes",
                    tool_name=tool_name,
                )
            chunks.append(chunk)
    return content_type, b"".join(chunks)


def _is_text_attachment(content_type: str, filename: str | None = None) -> bool:
    base_content_type = content_type.lower().split(";", 1)[0]
    if base_content_type.startswith("text/") or base_content_type in _TEXT_ATTACHMENT_TYPES:
        return True
    if filename:
        return filename.lower().endswith(_TEXT_ATTACHMENT_EXTENSIONS)
    return False


def _attachment_suffix(content_type: str, filename: str | None) -> str | None:
    suffix = Path(filename).suffix.lower() if filename else ""
    if suffix:
        return suffix
    base_content_type = content_type.lower().split(";", 1)[0]
    return _PARSER_SUFFIX_BY_CONTENT_TYPE.get(base_content_type)


def _cap_attachment_text(text: str, *, max_chars: int) -> tuple[str, bool]:
    text = text.strip()
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "...", True


async def _parsed_attachment_text(
    content: bytes,
    *,
    content_type: str,
    filename: str | None,
    max_chars: int,
) -> tuple[str | None, bool, str | None]:
    suffix = _attachment_suffix(content_type, filename)
    if suffix in _IMAGE_ATTACHMENT_EXTENSIONS:
        return None, False, "Image attachment; text extraction is not available"

    if suffix and suffix != ".htm":
        from framework.attachments.parsers import get_parser
        from framework.models.enums import FileType

        if FileType.is_supported(suffix):
            tmp_path = ""
            try:
                with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                    tmp.write(content)
                    tmp_path = tmp.name
                parsed = await get_parser(tmp_path).parse(tmp_path)
            finally:
                if tmp_path:
                    Path(tmp_path).unlink(missing_ok=True)
            text = str(parsed.get("text") or "")
            if not text.strip():
                return None, False, str(parsed.get("summary") or "") or None
            preview, truncated = _cap_attachment_text(text, max_chars=max_chars)
            return preview, truncated, str(parsed.get("summary") or "") or None

    if not _is_text_attachment(content_type, filename):
        return None, False, None

    text = content.decode("utf-8-sig", errors="replace")
    if content_type.lower().startswith("text/html") or suffix == ".htm":
        text = BeautifulSoup(text, "html.parser").get_text(separator=" ", strip=True)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    preview, truncated = _cap_attachment_text(text, max_chars=max_chars)
    return preview, truncated, None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="get_email",
    label="Get Email",
    description=(
        "Get a specific email by email_id. Returns "
        "{email: {email_id, provider_message_id, rfc_message_id, references, source, thread_id, subject, "
        "from, to, cc, body, direction, timestamp, attachments, ...}}. Body defaults to 50,000 chars; "
        "pass max_chars for a smaller cap."
    ),
    tags=["emails", "read", "graphql"],
    group="Emails",
    icon="gmail",
    source_type="emails",
)
async def get_email(email_id: str, max_chars: EmailBodyChars = MAX_EMAIL_BODY_CHARS) -> dict[str, Any]:
    """
    Get an email with bounded body text and attachment metadata.

    Args:
        email_id: Email identifier (`email_id`) from email/thread tool results.
        max_chars: Maximum body characters to return (1-50,000). Defaults to 50,000.
    """
    max_chars = validate_integer_range(
        max_chars,
        field_name="max_chars",
        tool_name="get_email",
        minimum=1,
        maximum=MAX_EMAIL_BODY_CHARS,
    )
    email = await _fetch_email_detail(email_id, include_body=True, tool_name="get_email")
    return {"email": _compact_email(email, include_body=True, max_body_chars=max_chars)}


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="get_email_attachment",
    label="Get Email Attachment",
    description=(
        "Open an email attachment by attachment_id from get_email/email_threads and return a bounded text preview "
        "for text-like attachments. Binary attachments return metadata only."
    ),
    tags=["emails", "attachments", "read", "graphql"],
    group="Emails",
    icon="gmail",
    source_type="emails",
)
async def get_email_attachment(
    attachment_id: str,
    filename: str | None = None,
    max_chars: EmailAttachmentTextChars = 4000,
) -> dict[str, Any]:
    """
    Read a provider email attachment when it is text-like.

    Args:
        attachment_id: Public attachment ID from get_email/email_threads attachment metadata.
        filename: Attachment filename from metadata, used only to recognize text-like octet-stream downloads.
        max_chars: Maximum text preview characters to return.
    """
    tool_name = "get_email_attachment"
    attachment_id = validate_exact_string(
        attachment_id,
        field_name="attachment_id",
        tool_name=tool_name,
        max_length=MAX_EMAIL_ID_CHARS,
    )
    filename = (
        validate_exact_string(filename, field_name="filename", tool_name=tool_name) if filename is not None else None
    )
    max_chars = validate_integer_range(
        max_chars,
        field_name="max_chars",
        minimum=1,
        maximum=MAX_EMAIL_ATTACHMENT_TEXT_CHARS,
        tool_name=tool_name,
    )

    response = await execute_graphql(
        "OpenEmailAttachment",
        OPEN_EMAIL_ATTACHMENT_QUERY,
        {"attachmentId": attachment_id},
        tool_name=tool_name,
    )
    result = extract_graphql_payload(response, "openEmailAttachment", tool_name=tool_name)
    if not isinstance(result, dict) or not isinstance(result.get("url"), str) or not result["url"]:
        raise ToolError("Email attachment response did not include a readable URL", tool_name=tool_name)

    url = result["url"]
    decoded = _decode_data_url(url, tool_name=tool_name)
    if decoded is None:
        content_type, content = await _download_attachment_url(url, tool_name=tool_name)
    else:
        content_type, content = decoded

    text, truncated, summary = await _parsed_attachment_text(
        content,
        content_type=content_type,
        filename=filename,
        max_chars=max_chars,
    )
    payload: dict[str, Any] = {
        "attachment_id": attachment_id,
        "filename": filename,
        "content_type": content_type,
        "byte_count": len(content),
        "cached": result.get("cached"),
        "expires_at": result.get("expiresAt"),
        "text_available": text is not None,
        "text_truncated": truncated,
        "text_char_limit": max_chars,
        "summary": summary,
    }
    if text is not None:
        payload["text"] = text
    return {"attachment": _prune_empty(payload)}


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="emails",
    cache="always",
    label="Search Emails",
    description=(
        "Search and filter emails. Supports keyword search (subject + preview) and structured filters "
        "(rep, account, sender, recipient, direction, date range). "
        "When rep_ids and account filters are all omitted, results are scoped to the current user "
        "(rep_ids=['self']); pass explicit filters to search team-wide. "
        "Returns {emails: [...], count, total, scope, scope_filters, pagination}. Each email has email_id, subject, "
        "from, to, direction, timestamp."
    ),
    tags=["emails", "search", "filter", "graphql"],
    group="Emails",
    icon="gmail",
    source_type="emails",
)
async def emails(
    query: str | None = None,
    rep_ids: EmailIdList | None = None,
    account_ids: EmailIdList | None = None,
    linked_only: bool | None = None,
    account_id: str | None = None,
    sender_email: EmailAddress | None = None,
    recipient_email: EmailAddress | None = None,
    direction: MessageDirection | None = None,
    days: EmailLookbackDays | None = None,
    start_date_time: str | None = None,
    end_date_time: str | None = None,
    limit: EmailSearchLimit = 25,
    offset: EmailOffset = 0,
) -> dict[str, Any]:
    """
    Search and filter emails. Supports keyword search and structured filters.
    When rep_ids and account filters are all omitted, results are scoped to the current user
    (rep_ids=["self"]); pass explicit filters to search team-wide.

    Args:
        query: Keyword search across email subject and preview text.
        rep_ids: Rep scope. Pass ["self"] for current user, explicit IDs, or ["all"] for managed team.
            When rep_ids and account filters are all omitted, results are scoped to the current user
            (rep_ids=["self"]); pass explicit filters to search team-wide.
        account_ids: Account IDs to scope by multiple accounts.
        account_id: Single account ID convenience filter. Use account_ids for multiple.
        linked_only: When true, only return emails linked to a CRM account.
        sender_email: Exact sender email address filter.
        recipient_email: Exact recipient email address filter (matches to/cc).
        direction: Email direction filter.
        days: Lookback window in days. Alternative to start_date_time/end_date_time.
        start_date_time: ISO 8601 range start. Alternative to days.
        end_date_time: ISO 8601 range end. Alternative to days.
        limit: Max emails to return.
        offset: Pagination offset.
    """
    tool_name = "emails"
    query = validate_non_empty_string(query, field_name="query", tool_name=tool_name) if query is not None else None
    rep_ids = _validate_string_list(rep_ids, field_name="rep_ids", tool_name=tool_name)
    account_ids = _validate_string_list(account_ids, field_name="account_ids", tool_name=tool_name)
    account_id = _validate_optional_id(account_id, field_name="account_id", tool_name=tool_name)
    sender_email = (
        _validate_email_address(sender_email, field_name="sender_email", tool_name=tool_name)
        if sender_email is not None
        else None
    )
    recipient_email = (
        _validate_email_address(recipient_email, field_name="recipient_email", tool_name=tool_name)
        if recipient_email is not None
        else None
    )
    days = (
        validate_integer_range(
            days,
            field_name="days",
            minimum=1,
            maximum=MAX_EMAIL_LOOKBACK_DAYS,
            tool_name=tool_name,
        )
        if days is not None
        else None
    )
    if days is not None and (start_date_time is not None or end_date_time is not None):
        raise ToolError("Use either days or start_date_time/end_date_time, not both", tool_name=tool_name)
    if start_date_time is not None:
        start = require_iso_datetime_tz(start_date_time, field_name="start_date_time", tool_name=tool_name)
    else:
        start = None
    if end_date_time is not None:
        end = require_iso_datetime_tz(end_date_time, field_name="end_date_time", tool_name=tool_name)
    else:
        end = None
    if start is not None and end is not None and end <= start:
        raise ToolError("end_date_time must be after start_date_time", tool_name=tool_name)
    if account_id is not None and account_ids:
        raise ToolError("Provide either account_id or account_ids, not both", tool_name=tool_name)
    limit = validate_integer_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_EMAIL_SEARCH_LIMIT,
        tool_name=tool_name,
    )
    offset = validate_integer_range(
        offset,
        field_name="offset",
        minimum=0,
        maximum=MAX_EMAIL_OFFSET,
        tool_name=tool_name,
    )

    field_map: dict[str, Any] = {
        "query": query,
        "repIds": rep_ids,
        "accountIds": account_ids,
        "linkedOnly": linked_only,
        "accountId": account_id,
        "senderEmails": [sender_email] if sender_email else None,
        "recipientEmails": [recipient_email] if recipient_email else None,
        "direction": direction,
        "days": days,
        "startDateTime": start_date_time,
        "endDateTime": end_date_time,
        "limit": limit,
        "offset": offset,
    }
    input_payload = {k: v for k, v in field_map.items() if v is not None}
    scope_filters = {
        key: value
        for key, value in {
            "rep_ids": rep_ids,
            "account_id": account_id,
            "account_ids": account_ids,
        }.items()
        if value is not None
    }
    if "repIds" not in input_payload and "accountId" not in input_payload and "accountIds" not in input_payload:
        input_payload["repIds"] = ["self"]

    response = await execute_graphql(
        "SearchSynclyEmails",
        FETCH_EMAILS_QUERY,
        {"input": input_payload},
        tool_name="emails",
    )
    result = extract_graphql_payload(response, "searchSynclyEmails", tool_name="emails")
    raw_emails = result.get("data") if isinstance(result, dict) else result
    if not isinstance(raw_emails, list):
        raise ToolError("Expected searchSynclyEmails.data to be a list", tool_name="emails")
    compact_emails = [_compact_email(email, include_body=False) for email in raw_emails if isinstance(email, dict)]
    pagination = result.get("pagination") if isinstance(result, dict) else None
    total = pagination.get("total") if isinstance(pagination, dict) else None
    return {
        "emails": compact_emails,
        "count": len(compact_emails),
        "total": total if isinstance(total, int) else len(compact_emails),
        "scope": (
            "self"
            if input_payload.get("repIds") == ["self"]
            and "accountId" not in input_payload
            and "accountIds" not in input_payload
            else "filtered"
        ),
        "scope_filters": scope_filters,
        "pagination": {
            "offset": offset,
            "limit": limit,
            "has_more": isinstance(total, int) and offset + len(compact_emails) < total,
        },
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_threads",
    cache="threshold",
    label="List Email Threads",
    description=(
        "Get email threads for an account. Pass account_id to fetch threads with pagination. "
        "Returns {threads: [{thread_id, email_count, last_email_timestamp, emails: [...]}], count, pagination}. "
        "Threads are grouped client-side from an approximation of the first (offset+limit)*5 emails "
        "(capped at 500); `count` and `pagination.total` are best-effort scan results, not full thread counts."
    ),
    tags=["emails", "threads", "records", "graphql"],
    group="Emails",
    icon="gmail",
    source_type="emails",
)
async def email_threads(
    account_id: str,
    offset: EmailThreadOffset = 0,
    limit: EmailThreadLimit = 25,
) -> dict[str, Any]:
    """
    Get email threads for an account.

    Threads are aggregated client-side. The underlying search scans up to
    (offset + limit) * 5 emails (capped at 500) and groups them by threadId,
    so the returned `count` and `pagination.total` reflect the threads
    discovered within that scan window, not the total thread count for the
    account.

    Args:
        account_id: Syncly account ID to fetch threads for.
        offset: Pagination offset over the grouped threads.
        limit: Maximum threads to return per call.
    """
    account_id = validate_exact_string(
        account_id,
        field_name="account_id",
        tool_name="email_threads",
        max_length=MAX_EMAIL_ID_CHARS,
    )
    offset = validate_integer_range(
        offset,
        field_name="offset",
        minimum=0,
        maximum=MAX_EMAIL_THREAD_OFFSET,
        tool_name="email_threads",
    )
    limit = validate_integer_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_EMAIL_THREAD_LIMIT,
        tool_name="email_threads",
    )

    query_input: dict[str, Any] = {
        "limit": min((offset + limit) * 5, MAX_EMAIL_THREAD_SCAN),
        "accountId": account_id,
    }

    response = await execute_graphql(
        "SearchSynclyEmails",
        FETCH_THREAD_EMAILS_QUERY,
        {"input": query_input},
        tool_name="email_threads",
    )
    search_result = extract_graphql_payload(response, "searchSynclyEmails", tool_name="email_threads")
    raw_emails = search_result.get("data") if isinstance(search_result, dict) else search_result
    if not isinstance(raw_emails, list):
        raise ToolError("Expected searchSynclyEmails.data to be a list", tool_name="email_threads")

    threads_map: dict[str, list[dict[str, Any]]] = {}
    for email in raw_emails:
        if not isinstance(email, dict):
            continue
        tid = email.get("threadId") or email.get("messageId") or ""
        if not tid:
            continue
        threads_map.setdefault(tid, []).append(email)

    grouped_threads: list[dict[str, Any]] = []
    for tid, emails in threads_map.items():
        emails.sort(key=lambda e: e.get("messageTimestamp") or "")
        grouped_threads.append(
            {
                "id": tid,
                "numberOfEmails": len(emails),
                "lastEmailTimestamp": emails[-1].get("messageTimestamp") if emails else None,
                "emails": emails,
            }
        )
    grouped_threads.sort(key=lambda t: t.get("lastEmailTimestamp") or "", reverse=True)
    page = grouped_threads[offset : offset + limit]
    compact_threads = [_compact_thread(thread) for thread in page]
    return {
        "threads": compact_threads,
        "count": len(grouped_threads),
        "pagination": {
            "total": len(grouped_threads),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(compact_threads) < len(grouped_threads),
        },
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="manage_email",
    label="Manage Email",
    description=(
        "Perform common inbox actions in one call: mark read/unread, star/unstar, "
        "trash, or restore. Trash/restore additionally require record_id. "
        "Returns {success, action, message_id}."
    ),
    tags=["emails", "triage", "manage", "graphql"],
    group="Emails",
    icon="gmail",
    source_type="emails",
    require_approval=True,
)
async def manage_email(
    action: EmailAction,
    email_message_id: str,
    record_id: str | None = None,
) -> dict[str, Any]:
    """
    Perform a single inbox-management action for an email.

    Args:
        action: Inbox action to perform.
        email_message_id: Provider message ID (message_id field from email/thread tool results).
        record_id: Record ID, needed for trash/restore actions.
    """
    validated_message_id = validate_exact_string(
        email_message_id,
        field_name="email_message_id",
        tool_name="manage_email",
        max_length=MAX_EMAIL_ID_CHARS,
    )

    operation_name: str
    query: str
    payload_key: str
    input_payload: dict[str, Any]

    if action == "mark_read":
        operation_name = "ToggleEmailRead"
        query = TOGGLE_EMAIL_READ_MUTATION
        payload_key = "toggleEmailRead"
        input_payload = {"messageId": validated_message_id, "unread": False}
    elif action == "mark_unread":
        operation_name = "ToggleEmailRead"
        query = TOGGLE_EMAIL_READ_MUTATION
        payload_key = "toggleEmailRead"
        input_payload = {"messageId": validated_message_id, "unread": True}
    elif action == "star":
        operation_name = "ToggleEmailStar"
        query = TOGGLE_EMAIL_STAR_MUTATION
        payload_key = "toggleEmailStar"
        input_payload = {"messageId": validated_message_id, "starred": True}
    elif action == "unstar":
        operation_name = "ToggleEmailStar"
        query = TOGGLE_EMAIL_STAR_MUTATION
        payload_key = "toggleEmailStar"
        input_payload = {"messageId": validated_message_id, "starred": False}
    elif action in {"trash", "restore"}:
        validated_record_id = _validate_optional_id(record_id, field_name="record_id", tool_name="manage_email")
        if validated_record_id is None:
            raise ToolError(
                "record_id is required for trash/restore actions",
                tool_name="manage_email",
            )
        operation_name = "TrashEmail" if action == "trash" else "RestoreEmail"
        query = TRASH_EMAIL_MUTATION if action == "trash" else RESTORE_EMAIL_MUTATION
        payload_key = "trashEmail" if action == "trash" else "restoreEmail"
        input_payload = {
            "messageId": validated_message_id,
            "recordId": validated_record_id,
        }
    else:
        raise ToolError(f"Unsupported action: {action}", tool_name="manage_email")

    response = await execute_graphql(
        operation_name,
        query,
        {"input": input_payload},
        tool_name="manage_email",
    )
    result = extract_graphql_payload(response, payload_key, tool_name="manage_email")
    if not isinstance(result, dict) or not result.get("success"):
        error_msg = result.get("message", "Unknown error") if isinstance(result, dict) else "No response"
        raise ToolError(f"Failed to {action}: {error_msg}", tool_name="manage_email")

    return {
        "success": True,
        "action": action,
        "message_id": result.get("messageId") or validated_message_id,
    }


@depends_on_client("graphql")
@tool(
    agent=["MainAgent", EMAILS_AGENT_NAME],
    name="send_email",
    label="Send Email",
    description=(
        "Send an email via your connected email provider. Works for new emails, "
        "replies (prefer reply_to_email_id; or pass provider-appropriate in_reply_to + thread_id), "
        "and forwards (pass forwarded_message_id). "
        "This tool requires user approval before sending. "
        "Reply-all is caller-composed: pass the desired to/cc recipients; this tool does not infer them. "
        "Attachments must be AgentFlow uploaded/generated file IDs from uploads, search_attachments, or save_as_file. "
        "When the email provider exposes a thread id, returns available_goal_waits with a ready mail.email_received "
        "threadId branch for goal reply waits. Use that branch; do not approximate reply correlation with subject text."
    ),
    tags=["emails", "send", "reply", "forward", "graphql"],
    group="Emails",
    icon="gmail",
    require_approval=True,
)
async def send_email(
    to: EmailRecipientString,
    subject: str = "",
    body: str = "",
    cc: EmailRecipientString | None = None,
    bcc: EmailRecipientString | None = None,
    attachments: EmailAttachmentIdList | None = None,
    reply_to_email_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    thread_id: str | None = None,
    forwarded_message_id: str | None = None,
) -> dict[str, Any]:
    """
    Send an email using the connected email integration.
    For replies, prefer reply_to_email_id so the tool can derive provider-appropriate threading metadata.
    Alternatively, pass provider-appropriate in_reply_to and thread_id so the email lands in the correct thread.
    For reply-all, pass the intended to/cc recipients explicitly; this tool does not infer recipients.
    For forwards, pass forwarded_message_id — original body and
    attachments are included automatically.

    Args:
        to: Primary recipients, comma-separated email addresses.
        subject: Email subject line. For forwards, defaults to "Fwd: {original subject}" if empty.
        body: Email body content. Supports HTML. For forwards, this is the comment above the forwarded content.
        cc: CC recipients, comma-separated email addresses.
        bcc: BCC recipients, comma-separated email addresses.
        attachments: AgentFlow uploaded/generated file IDs from uploads, search_attachments, or save_as_file.
        reply_to_email_id: Syncly email_id of the email being replied to. Derives provider-appropriate threading.
        in_reply_to: RFC Message-ID header for Google, or provider message ID for Microsoft.
        references: Space-separated RFC Message-IDs for Google threading.
        thread_id: Provider thread ID. Ensures email appears in the thread.
        forwarded_message_id: Provider message ID of the email to forward.
            Original body and attachments are carried over.
    """
    reply_to_email_id = _validate_optional_id(
        reply_to_email_id,
        field_name="reply_to_email_id",
        tool_name="send_email",
    )
    in_reply_to = _validate_optional_id(in_reply_to, field_name="in_reply_to", tool_name="send_email")
    thread_id = _validate_optional_id(thread_id, field_name="thread_id", tool_name="send_email")
    forwarded_message_id = _validate_optional_id(
        forwarded_message_id,
        field_name="forwarded_message_id",
        tool_name="send_email",
    )
    references = (
        validate_exact_string(references, field_name="references", tool_name="send_email")
        if references is not None
        else None
    )
    is_forward = forwarded_message_id is not None
    if is_forward and any(value is not None for value in (reply_to_email_id, in_reply_to, references, thread_id)):
        raise ToolError("forwarded_message_id cannot be combined with reply threading fields", tool_name="send_email")
    if reply_to_email_id and (in_reply_to or references):
        raise ToolError(
            "reply_to_email_id cannot be combined with explicit in_reply_to or references",
            tool_name="send_email",
        )
    if reply_to_email_id:
        reply_email = await _fetch_email_detail(reply_to_email_id, include_body=False, tool_name="send_email")
        resolved_thread_id = _validate_optional_id(
            reply_email.get("threadId"),
            field_name="reply_to_email_id.thread_id",
            tool_name="send_email",
        )
        if resolved_thread_id is None:
            raise ToolError("reply_to_email_id.thread_id is required", tool_name="send_email")
        if thread_id and thread_id != resolved_thread_id:
            raise ToolError("reply_to_email_id does not belong to thread_id", tool_name="send_email")
        try:
            in_reply_to, references = reply_threading_from_email(reply_email)
        except ValueError as exc:
            raise ToolError(str(exc), tool_name="send_email") from exc
        thread_id = resolved_thread_id

    has_reply_field = any(value is not None for value in (in_reply_to, references, thread_id))
    if has_reply_field and not (in_reply_to and thread_id):
        raise ToolError("Replies require both in_reply_to and thread_id", tool_name="send_email")

    to = _validate_email_recipients(to, field_name="to", tool_name="send_email", required=True)
    if not is_forward and (not subject or not subject.strip()):
        raise ToolError("Email subject is required", tool_name="send_email")
    if not is_forward and (not body or not body.strip()):
        raise ToolError("Email body content is required", tool_name="send_email")

    variables: dict[str, Any] = {
        "input": {
            "to": to,
            "subject": subject or "",
            "body": body or "",
        }
    }
    cc = _validate_email_recipients(cc, field_name="cc", tool_name="send_email")
    bcc = _validate_email_recipients(bcc, field_name="bcc", tool_name="send_email")
    if cc:
        variables["input"]["cc"] = cc
    if bcc:
        variables["input"]["bcc"] = bcc
    if in_reply_to:
        variables["input"]["inReplyTo"] = in_reply_to
    if references:
        variables["input"]["references"] = references
    if thread_id:
        variables["input"]["threadId"] = thread_id
    if is_forward:
        variables["input"]["forwardedMessageId"] = forwarded_message_id
    cleaned_attachments = await resolve_file_attachments(
        _validate_attachment_ids(attachments, tool_name="send_email"),
        tool_name="send_email",
    )
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments

    response = await execute_graphql(
        "SendEmail",
        SEND_EMAIL_MUTATION,
        variables,
        tool_name="send_email",
    )
    send_result = extract_graphql_payload(response, "sendEmail", tool_name="send_email")
    if not isinstance(send_result, dict) or not send_result.get("success"):
        error_msg = send_result.get("message", "Unknown error") if isinstance(send_result, dict) else "No response"
        raise ToolError(f"Failed to send email: {error_msg}", tool_name="send_email")

    message_id = send_result.get("message_id")
    if not isinstance(message_id, str) or not message_id or message_id != message_id.strip():
        raise ToolError("Email provider did not return a valid message_id", tool_name="send_email")
    result_thread_id = _validate_optional_id(
        send_result.get("thread_id"),
        field_name="sendEmail.thread_id",
        tool_name="send_email",
    )
    result: dict[str, Any] = {
        "success": True,
        "message_id": message_id,
    }
    if result_thread_id:
        result["thread_id"] = result_thread_id
        result["available_goal_waits"] = [_same_thread_reply_goal_wait(result_thread_id)]
    action_handle: dict[str, Any] = {
        "kind": "email_message",
        "origin": "agent",
        "message_id": message_id,
    }
    if result_thread_id:
        action_handle["thread_id"] = result_thread_id
    result["action_handle"] = action_handle
    return result


# ---------------------------------------------------------------------------
# Thread Participant Lookup
# ---------------------------------------------------------------------------

SEARCH_THREAD_PARTICIPANTS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      from { email }
      to { email }
      cc { email }
    }
  }
}
"""


async def _resolve_thread_participants(
    thread_id: str,
    sender_email: str | None = None,
    primary_recipient_email: str | None = None,
    max_lookups: int = 5,
) -> list[dict[str, Any]]:
    """
    Core logic for resolving external thread participants.
    Returns list of dicts with name, email, and title for each external participant.
    Used by both the get_thread_participants tool and the sidebar pre-compilation.
    """
    from tools.records.queries import SEARCH_SYNCLY_CONTACTS_QUERY

    data = await execute_graphql(
        "SearchSynclyEmails",
        SEARCH_THREAD_PARTICIPANTS_QUERY,
        {
            "input": {
                "filters": {"threadId": {"values": [thread_id]}},
                "limit": 50,
            }
        },
        tool_name="get_thread_participants",
    )
    raw_data = (data.get("searchSynclyEmails") or {}).get("data") or []
    emails_data = [e for e in raw_data if isinstance(e, dict)]

    sender_domain = (sender_email or "").split("@")[-1].lower() if sender_email else ""
    skip_emails = {
        (sender_email or "").lower(),
        (primary_recipient_email or "").lower(),
    }

    external_emails: set[str] = set()
    for email in emails_data:
        for field in ("from", "to", "cc"):
            recipients = email.get(field) or []
            if not isinstance(recipients, list):
                continue
            for recipient in recipients:
                if not isinstance(recipient, dict):
                    continue
                addr = (recipient.get("email") or "").lower().strip()
                if not addr or addr in skip_emails:
                    continue
                domain = addr.split("@")[-1]
                if sender_domain and domain == sender_domain:
                    continue
                external_emails.add(addr)

    if not external_emails:
        return []

    all_emails = sorted(external_emails)
    lookup_emails = all_emails[:max_lookups]

    contact_map: dict[str, dict[str, Any]] = {}
    if lookup_emails:
        try:
            result = await execute_graphql(
                "SearchSynclyContacts",
                SEARCH_SYNCLY_CONTACTS_QUERY,
                {
                    "input": {
                        "filters": [{"terms": {"email.keyword": lookup_emails}}],
                        "limit": len(lookup_emails),
                    }
                },
                tool_name="get_thread_participants",
            )
            contacts = (result or {}).get("searchSynclyContacts", {}).get("data", [])
            for c in contacts:
                addr = (c.get("email") or "").lower().strip()
                if addr:
                    name = f"{c.get('firstName', '')} {c.get('lastName', '')}".strip()
                    contact_map[addr] = {
                        "email": addr,
                        "name": name or addr,
                        "title": c.get("title"),
                        "account_id": c.get("accountId"),
                    }
        except (KeyError, ValueError, RuntimeError):
            logger.debug("Batch contact lookup failed", exc_info=True)

    enriched = [
        contact_map.get(addr, {"email": addr, "name": addr, "title": None, "account_id": None})
        for addr in lookup_emails
    ]
    unenriched = [{"email": addr, "name": addr, "title": None, "account_id": None} for addr in all_emails[max_lookups:]]
    return enriched + unenriched


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="get_thread_participants",
    label="Get Thread Participants",
    description=(
        "Look up external participants in an email thread. Returns names, titles, and "
        "account IDs for non-internal contacts found in the thread's from/to/cc fields. "
        "Excludes the sender and primary recipient (pass those to filter them out)."
    ),
    tags=["emails", "contacts", "thread", "graphql"],
    group="Emails",
    icon="gmail",
    source_type="emails",
)
async def get_thread_participants(
    thread_id: str,
    sender_email: EmailAddress | None = None,
    primary_recipient_email: EmailAddress | None = None,
) -> dict[str, Any]:
    """
    Get external participants in an email thread with CRM contact details.

    Args:
        thread_id: Thread ID to look up participants for.
        sender_email: Sender's email to exclude from results.
        primary_recipient_email: Primary recipient's email to exclude from results.
    """
    thread_id = validate_exact_string(
        thread_id,
        field_name="thread_id",
        tool_name="get_thread_participants",
        max_length=MAX_EMAIL_ID_CHARS,
    )
    sender_email = _validate_optional_email_address(
        sender_email,
        field_name="sender_email",
        tool_name="get_thread_participants",
    )
    primary_recipient_email = _validate_optional_email_address(
        primary_recipient_email,
        field_name="primary_recipient_email",
        tool_name="get_thread_participants",
    )

    participants = await _resolve_thread_participants(
        thread_id,
        sender_email,
        primary_recipient_email,
    )
    return {"participants": participants, "count": len(participants)}
