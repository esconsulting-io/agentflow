"""
Email Tools for EmailsAgent

GraphQL-based tools for email search, detail, threads, inbox management, drafting, and sending.
"""

import asyncio
import base64
import html
import logging
import mimetypes
import re
from typing import Any, Literal

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.attachments import get_attachment_metadata
from framework.base_client import depends_on_client
from framework.context.tool_context import get_tenant_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.services.s3_service import get_s3_service
from tools.internal.graphql_helper import execute_graphql

EMAILS_AGENT_NAME = "EmailsAgent"

logger = logging.getLogger(__name__)

MessageDirection = Literal["INBOUND", "OUTBOUND"]
EmailAction = Literal["mark_read", "mark_unread", "star", "unstar", "trash", "restore"]


# ---------------------------------------------------------------------------
# GraphQL Queries
# ---------------------------------------------------------------------------

FETCH_EMAILS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      hashedEmailId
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
      hashedEmailId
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
      attachments { id fileName contentType sizeBytes isInline contentId }
    }
    pagination { total offset limit }
  }
}
"""

SEARCH_EMAIL_BY_ID_QUERY = """
query SearchEmailById($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId subject messageId direction messageTimestamp threadId bodyS3Key
      from { email }
      to { email }
      cc { email }
      bcc { email }
      preview
      hasAttachments
      attachments { id fileName contentType sizeBytes isInline contentId }
      accounts { accountId accountName }
    }
  }
}
"""

GET_EMAIL_BODY_QUERY = """
query GetEmailBody($bodyS3Key: String!) {
  getEmailBody(bodyS3Key: $bodyS3Key)
}
"""


# ---------------------------------------------------------------------------
# GraphQL Mutations
# ---------------------------------------------------------------------------

SEND_EMAIL_MUTATION = """
mutation SendEmail($input: SendEmailInput!) {
  sendEmail(input: $input) {
    success
    message_id
    message
  }
}
"""

CREATE_EMAIL_DRAFT_MUTATION = """
mutation CreateEmailDraft($input: CreateEmailDraftInput!) {
  createEmailDraft(input: $input) {
    success
    draft_id
    message
  }
}
"""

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


def _extract_required_payload(
    response: dict[str, Any],
    key: str,
    *,
    tool_name: str,
) -> Any:
    if key in response:
        return response[key]
    if isinstance(response.get("data"), dict) and key in response["data"]:
        return response["data"][key]
    raise ToolError(
        f"Missing required GraphQL key `{key}` in {tool_name} response",
        tool_name=tool_name,
    )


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


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_MAX_BODY_CHARS = 4000


def _html_to_plain_text(raw: str, max_chars: int = _MAX_BODY_CHARS) -> str:
    text = _HTML_TAG_RE.sub(" ", raw)
    text = html.unescape(text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "..."
    return text


def _compact_email(email: dict[str, Any], include_body: bool = False) -> dict[str, Any]:
    email_id = email.get("hashedEmailId") or email.get("emailId")
    preview = email.get("preview") or email.get("snippet")
    compact: dict[str, Any] = {
        "email_id": email_id,
        "message_id": email.get("messageId"),
        "thread_id": email.get("threadId"),
        "subject": email.get("subject"),
        "from": _recipient_emails(email.get("from")),
        "to": _recipient_emails(email.get("to")),
        "cc": _recipient_emails(email.get("cc")),
        "bcc": _recipient_emails(email.get("bcc")),
        "direction": email.get("direction"),
        "timestamp": email.get("messageTimestamp"),
        "preview": preview,
    }
    if include_body:
        raw_body = email.get("body")
        if isinstance(raw_body, str) and raw_body.strip():
            compact["body"] = _html_to_plain_text(raw_body)
        accounts = email.get("accounts")
        if isinstance(accounts, list) and accounts:
            compact["account"] = accounts[0].get("accountName", "")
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


async def _resolve_tool_attachments(
    attachments: list[str] | None,
) -> list[dict[str, str]]:
    if not attachments:
        return []

    tenant_id = get_tenant_id()
    if not tenant_id:
        raise ToolError(
            "Tenant context is required to resolve email attachments",
            tool_name="emails",
        )

    # Filter valid IDs
    valid_ids = [fid for raw in attachments if (fid := str(raw or "").strip())]
    if not valid_ids:
        return []

    s3_service = get_s3_service(tenant_id)
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve_one(file_id: str) -> dict[str, str]:
        async with sem:
            metadata = await get_attachment_metadata(file_id)
            if not metadata:
                raise ToolError(f"Attachment {file_id} not found", tool_name="emails")

            s3_key = metadata.get("s3_key")
            if not s3_key:
                raise ToolError(f"Attachment {file_id} is missing storage key", tool_name="emails")

            content_bytes = await s3_service.download_file(s3_key, return_content=True)
            if not isinstance(content_bytes, (bytes, bytearray)):
                raise ToolError(f"Attachment {file_id} content could not be loaded", tool_name="emails")

            filename = str(metadata.get("original_name") or file_id)
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            return {
                "fileId": file_id,
                "name": filename,
                "contentType": content_type,
                "contentBase64": base64.b64encode(content_bytes).decode("utf-8"),
            }

    results = await asyncio.gather(*(_resolve_one(fid) for fid in valid_ids), return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return [r for r in results if not isinstance(r, BaseException)]


async def _fetch_email_detail(
    email_id: str,
    *,
    include_body: bool = True,
    tool_name: str = "get_email",
) -> dict[str, Any]:
    data = await execute_graphql(
        "SearchEmailById",
        SEARCH_EMAIL_BY_ID_QUERY,
        {"input": {"filters": {"ids": {"values": [email_id]}}, "limit": 1}},
        tool_name=tool_name,
    )
    payload = data.get("searchSynclyEmails", {}) if isinstance(data, dict) else {}
    results = payload.get("data") or []
    if not results:
        raise ToolError(f"Email not found: {email_id}", tool_name=tool_name)
    email = results[0]

    if include_body:
        body_s3_key = email.get("bodyS3Key")
        if body_s3_key:
            body_data = await execute_graphql(
                "GetEmailBody",
                GET_EMAIL_BODY_QUERY,
                {"bodyS3Key": body_s3_key},
                tool_name=tool_name,
            )
            email["body"] = body_data.get("getEmailBody") if isinstance(body_data, dict) else None

    return email


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="get_email",
    label="Get Email",
    description="Get a specific email by email_id. Returns {email: {email_id, subject, from, to, cc, body, direction, timestamp, attachments, ...}}.",
    tags=["emails", "read", "graphql"],
    group="Emails",
    icon="emails",
    icon_type="custom",
    source_type="emails",
)
async def get_email(email_id: str) -> dict[str, Any]:
    """
    Get an email with complete details including body.

    Args:
        email_id: Email identifier (`email_id`) from email/thread tool results.
    """
    email = await _fetch_email_detail(email_id, include_body=True, tool_name="get_email")
    return {"email": _compact_email(email, include_body=True)}


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="emails",
    label="Search Emails",
    description=(
        "Search and filter emails. Supports keyword search (subject + preview) and structured filters "
        "(rep, account, sender, recipient, direction, date range). "
        "Returns {emails: [...], count: int}. Each email has email_id, subject, from, to, direction, timestamp."
    ),
    tags=["emails", "search", "filter", "graphql"],
    group="Emails",
    icon="emails",
    icon_type="custom",
    source_type="emails",
)
async def emails(
    query: str | None = None,
    rep_ids: list[str] | None = None,
    account_ids: list[str] | None = None,
    linked_only: bool | None = None,
    account_id: str | None = None,
    sender_email: str | None = None,
    recipient_email: str | None = None,
    direction: MessageDirection | None = None,
    days: int | None = None,
    start_date_time: str | None = None,
    end_date_time: str | None = None,
    limit: int | None = 25,
    offset: int | None = 0,
) -> dict[str, Any]:
    """
    Search and filter emails. Supports keyword search and structured filters.

    Args:
        query: Keyword search across email subject and preview text.
        rep_ids: Rep scope. Pass ["self"] for current user, explicit IDs, or ["all"] for managed team.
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

    response = await execute_graphql(
        "SearchSynclyEmails",
        FETCH_EMAILS_QUERY,
        {"input": input_payload},
        tool_name="emails",
    )
    result = _extract_required_payload(response, "searchSynclyEmails", tool_name="emails")
    raw_emails = result.get("data") if isinstance(result, dict) else result
    if not isinstance(raw_emails, list):
        raise ToolError("Expected searchSynclyEmails.data to be a list", tool_name="emails")
    compact_emails = [_compact_email(email, include_body=False) for email in raw_emails if isinstance(email, dict)]
    return {
        "emails": compact_emails,
        "count": len(compact_emails),
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_threads",
    label="List Email Threads",
    description="Get email threads for a record or account. Pass record_id for CRM record threads or account_id for account-level threads with pagination. Returns {threads: [{thread_id, email_count, last_email_timestamp, emails: [...]}], count: int}.",
    tags=["emails", "threads", "records", "graphql"],
    group="Emails",
    icon="emails",
    icon_type="custom",
    source_type="emails",
)
async def email_threads(
    record_id: str | None = None,
    account_id: str | None = None,
    days: int = 30,
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """
    Get email threads for a record or account.

    Args:
        record_id: Integration record UUID. Uses date-window filtering via days. Provide record_id or account_id.
        account_id: Account ID. Uses offset/limit pagination. Provide record_id or account_id.
        days: Lookback window in days when using record_id.
        offset: Pagination offset when using account_id.
        limit: Pagination limit when using account_id.
    """
    if record_id and account_id:
        raise ToolError("Provide record_id or account_id, not both", tool_name="email_threads")
    if not record_id and not account_id:
        raise ToolError("Either record_id or account_id is required", tool_name="email_threads")

    query_input: dict[str, Any] = {"limit": min((offset + limit) * 5, 500)}
    if record_id:
        query_input["recordId"] = record_id
        query_input["days"] = days
    elif account_id:
        query_input["accountId"] = account_id.strip()

    response = await execute_graphql(
        "SearchSynclyEmails",
        FETCH_THREAD_EMAILS_QUERY,
        {"input": query_input},
        tool_name="email_threads",
    )
    search_result = _extract_required_payload(response, "searchSynclyEmails", tool_name="email_threads")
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
        "pagination": {"total": len(grouped_threads), "offset": offset, "limit": limit},
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="manage_email",
    label="Manage Email",
    description="Perform common inbox actions in one call: mark read/unread, star/unstar, trash, or restore. Returns {success, action, message_id}.",
    tags=["emails", "triage", "manage", "graphql"],
    group="Emails",
    icon="emails",
    icon_type="custom",
    source_type="emails",
)
async def manage_email(
    action: EmailAction,
    message_id: str,
    record_id: str | None = None,
    allow_db_only_when_not_found: bool = False,
) -> dict[str, Any]:
    """
    Perform a single inbox-management action for an email.

    Args:
        action: Inbox action to perform.
        message_id: Provider message ID (message_id field from email/thread tool results).
        record_id: Record ID, needed for trash/restore actions.
        allow_db_only_when_not_found: Fallthrough behavior for trash/restore.
    """
    if not message_id or not message_id.strip():
        raise ToolError("message_id is required", tool_name="manage_email")
    normalized_message_id = message_id.strip()

    operation_name: str
    query: str
    payload_key: str
    input_payload: dict[str, Any]

    if action == "mark_read":
        operation_name = "ToggleEmailRead"
        query = TOGGLE_EMAIL_READ_MUTATION
        payload_key = "toggleEmailRead"
        input_payload = {"messageId": normalized_message_id, "unread": False}
    elif action == "mark_unread":
        operation_name = "ToggleEmailRead"
        query = TOGGLE_EMAIL_READ_MUTATION
        payload_key = "toggleEmailRead"
        input_payload = {"messageId": normalized_message_id, "unread": True}
    elif action == "star":
        operation_name = "ToggleEmailStar"
        query = TOGGLE_EMAIL_STAR_MUTATION
        payload_key = "toggleEmailStar"
        input_payload = {"messageId": normalized_message_id, "starred": True}
    elif action == "unstar":
        operation_name = "ToggleEmailStar"
        query = TOGGLE_EMAIL_STAR_MUTATION
        payload_key = "toggleEmailStar"
        input_payload = {"messageId": normalized_message_id, "starred": False}
    elif action in {"trash", "restore"}:
        if not record_id or not record_id.strip():
            raise ToolError(
                "record_id is required for trash/restore actions",
                tool_name="manage_email",
            )
        operation_name = "TrashEmail" if action == "trash" else "RestoreEmail"
        query = TRASH_EMAIL_MUTATION if action == "trash" else RESTORE_EMAIL_MUTATION
        payload_key = "trashEmail" if action == "trash" else "restoreEmail"
        input_payload = {
            "messageId": normalized_message_id,
            "recordId": record_id.strip(),
            "allowDbOnlyWhenNotFound": allow_db_only_when_not_found,
        }
    else:
        raise ToolError(f"Unsupported action: {action}", tool_name="manage_email")

    response = await execute_graphql(
        operation_name,
        query,
        {"input": input_payload},
        tool_name="manage_email",
    )
    result = _extract_required_payload(response, payload_key, tool_name="manage_email")
    if not isinstance(result, dict) or not result.get("success"):
        error_msg = result.get("message", "Unknown error") if isinstance(result, dict) else "No response"
        raise ToolError(f"Failed to {action}: {error_msg}", tool_name="manage_email")

    return {
        "success": True,
        "action": action,
        "message_id": result.get("messageId") or normalized_message_id,
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="draft_email",
    label="Draft Email",
    description=(
        "Create an email draft in your inbox. Works for new emails, "
        "replies (pass in_reply_to + thread_id), and forwards (pass forwarded_message_id). "
        "Returns {success, draft_id}."
    ),
    tags=["emails", "draft", "compose", "reply", "forward", "graphql"],
    group="Emails",
    icon="emails",
    icon_type="custom",
)
async def draft_email(
    to: str,
    subject: str = "",
    body: str = "",
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    thread_id: str | None = None,
    forwarded_message_id: str | None = None,
) -> dict[str, Any]:
    """
    Create an email draft that appears in your connected email provider's drafts.
    For replies, pass in_reply_to and thread_id so the draft lands in the correct thread.
    For forwards, pass forwarded_message_id — original body and attachments are included automatically.

    Args:
        to: Recipient email address.
        subject: Email subject line. For forwards, defaults to "Fwd: {original subject}" if empty.
        body: Email body content. Supports HTML. For forwards, this is the comment above the forwarded content.
        cc: CC recipients, comma-separated email addresses.
        bcc: BCC recipients, comma-separated email addresses.
        attachments: Attachment file IDs from prior email results.
        in_reply_to: Message-ID of the email being replied to (from get_email messageId field). Creates a reply draft.
        references: Space-separated Message-IDs for threading (from the email headers).
        thread_id: Provider thread ID (from thread data). Ensures draft appears in the thread.
        forwarded_message_id: Provider message ID of the email to forward. Original body and attachments are carried over.
    """
    is_forward = bool(forwarded_message_id and forwarded_message_id.strip())

    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="draft_email")
    if not is_forward and (not subject or not subject.strip()):
        raise ToolError("Email subject is required", tool_name="draft_email")
    if not is_forward and (not body or not body.strip()):
        raise ToolError("Email body content is required", tool_name="draft_email")

    to = to.strip()
    if "@" not in to or "." not in to:
        raise ToolError(f"Invalid email format: {to}", tool_name="draft_email")

    variables: dict[str, Any] = {
        "input": {
            "to": to,
            "subject": (subject or "").strip(),
            "body": (body or "").strip(),
        }
    }
    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    if in_reply_to and in_reply_to.strip():
        variables["input"]["inReplyTo"] = in_reply_to.strip()
    if references and references.strip():
        variables["input"]["references"] = references.strip()
    if thread_id and thread_id.strip():
        variables["input"]["threadId"] = thread_id.strip()
    if is_forward:
        variables["input"]["forwardedMessageId"] = forwarded_message_id.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments

    response = await execute_graphql(
        "CreateEmailDraft",
        CREATE_EMAIL_DRAFT_MUTATION,
        variables,
        tool_name="draft_email",
    )
    draft_result = _extract_required_payload(response, "createEmailDraft", tool_name="draft_email")
    if not isinstance(draft_result, dict) or not draft_result.get("success"):
        error_msg = draft_result.get("message", "Unknown error") if isinstance(draft_result, dict) else "No response"
        raise ToolError(f"Failed to create draft: {error_msg}", tool_name="draft_email")

    return {
        "success": True,
        "draft_id": draft_result.get("draft_id"),
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="send_email",
    label="Send Email",
    description=(
        "Send an email via your connected email provider. Works for new emails, "
        "replies (pass in_reply_to + thread_id), and forwards (pass forwarded_message_id). "
        "Returns {success, message_id}."
    ),
    tags=["emails", "send", "reply", "forward", "graphql"],
    group="Emails",
    icon="emails",
    icon_type="custom",
)
async def send_email(
    to: str,
    subject: str = "",
    body: str = "",
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    thread_id: str | None = None,
    forwarded_message_id: str | None = None,
) -> dict[str, Any]:
    """
    Send an email using the connected email integration.
    For replies, pass in_reply_to and thread_id so the email lands in the correct thread.
    For forwards, pass forwarded_message_id — original body and attachments are included automatically.

    Args:
        to: Recipient email address.
        subject: Email subject line. For forwards, defaults to "Fwd: {original subject}" if empty.
        body: Email body content. Supports HTML. For forwards, this is the comment above the forwarded content.
        cc: CC recipients, comma-separated email addresses.
        bcc: BCC recipients, comma-separated email addresses.
        attachments: Attachment file IDs from prior email results.
        in_reply_to: Message-ID of the email being replied to. Creates a reply in the thread.
        references: Space-separated Message-IDs for threading.
        thread_id: Provider thread ID. Ensures email appears in the thread.
        forwarded_message_id: Provider message ID of the email to forward. Original body and attachments are carried over.
    """
    is_forward = bool(forwarded_message_id and forwarded_message_id.strip())

    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="send_email")
    if not is_forward and (not subject or not subject.strip()):
        raise ToolError("Email subject is required", tool_name="send_email")
    if not is_forward and (not body or not body.strip()):
        raise ToolError("Email body content is required", tool_name="send_email")

    to = to.strip()
    if "@" not in to or "." not in to:
        raise ToolError(f"Invalid email format: {to}", tool_name="send_email")

    variables: dict[str, Any] = {
        "input": {
            "to": to,
            "subject": (subject or "").strip(),
            "body": (body or "").strip(),
        }
    }
    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    if in_reply_to and in_reply_to.strip():
        variables["input"]["inReplyTo"] = in_reply_to.strip()
    if references and references.strip():
        variables["input"]["references"] = references.strip()
    if thread_id and thread_id.strip():
        variables["input"]["threadId"] = thread_id.strip()
    if is_forward:
        variables["input"]["forwardedMessageId"] = forwarded_message_id.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments

    response = await execute_graphql(
        "SendEmail",
        SEND_EMAIL_MUTATION,
        variables,
        tool_name="send_email",
    )
    send_result = _extract_required_payload(response, "sendEmail", tool_name="send_email")
    if not isinstance(send_result, dict) or not send_result.get("success"):
        error_msg = send_result.get("message", "Unknown error") if isinstance(send_result, dict) else "No response"
        raise ToolError(f"Failed to send email: {error_msg}", tool_name="send_email")

    return {
        "success": True,
        "message_id": send_result.get("message_id"),
    }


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
    from tools.records.records_tools import SEARCH_SYNCLY_CONTACTS_QUERY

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
        except Exception:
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
    icon="emails",
    icon_type="custom",
    source_type="emails",
)
async def get_thread_participants(
    thread_id: str,
    sender_email: str | None = None,
    primary_recipient_email: str | None = None,
) -> dict[str, Any]:
    """
    Get external participants in an email thread with CRM contact details.

    Args:
        thread_id: Thread ID to look up participants for.
        sender_email: Sender's email to exclude from results.
        primary_recipient_email: Primary recipient's email to exclude from results.
    """
    if not thread_id or not thread_id.strip():
        raise ToolError(
            "thread_id is required.",
            tool_name="get_thread_participants",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    participants = await _resolve_thread_participants(
        thread_id.strip(),
        sender_email,
        primary_recipient_email,
    )
    return {"participants": participants, "count": len(participants)}
