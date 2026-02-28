"""
Email Tools for EmailsAgent

Clean, unified GraphQL-based tools mirroring the meetings tools pattern.
These tools interact with the email endpoints defined in your API's GraphQL schema.
"""

from typing import Any, Literal
import logging
import base64
import mimetypes

from framework.decorators import tool
from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from framework.attachments import get_attachment_metadata
from framework.services.s3_service import get_s3_service
from framework.context.tool_context import get_tenant_id
from tools.internal.graphql_helper import execute_graphql

# Use dynamic agent name for consistency
EMAILS_AGENT_NAME = "EmailsAgent"

logger = logging.getLogger(__name__)

# Email direction for filtering
MessageDirection = Literal["INBOUND", "OUTBOUND"]
EmailAction = Literal["mark_read", "mark_unread", "star", "unstar", "trash", "restore"]
# Analytics time interval granularity
AnalyticsInterval = Literal["monthly", "weekly", "daily", "quarterly", "yearly"]
# Analytics timeframe presets
AnalyticsTimeframe = Literal["past_week", "past_month", "past_quarter", "past_year"]

# GraphQL Queries
FETCH_EMAILS_QUERY = """
query FetchEmails($input: FetchEmailsInput) {
  fetchEmails(input: $input) {
    id
    hashedEmailId
    threadId
    from { email }
    subject
    messageId
    direction
    sourceRecordId
    messageTimestamp
    snippet
  }
}
"""

FETCH_RECORD_THREADS_QUERY = """
query FetchRecordThreads($input: FetchRecordEmailsInput!) {
  fetchRecordThreads(input: $input) {
    id
    numberOfEmails
    lastEmailTimestamp
    emails {
      id
      hashedEmailId
      threadId
      from { email }
      subject
      messageId
      direction
      sourceRecordId
      messageTimestamp
      snippet
    }
  }
}
"""

SEARCH_EMAIL_BY_ID_QUERY = """
query SearchEmailById($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId uuid subject messageId direction messageTimestamp threadId source bodyS3Key
      from { email closestRecordUuid }
      to { email closestRecordUuid }
      cc { email closestRecordUuid }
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

# Account-centric threads (used elsewhere in Syncly GraphQL)
ACCOUNT_EMAIL_THREADS_QUERY = """
query GetAccountEmailThreads($input: IntegrationThreadsInput!) {
  getAccountEmailThreads(input: $input) {
    data {
      id
      numberOfEmails
      lastEmailTimestamp
      emails {
        id
        hashedEmailId
        threadId
        from { email }
        subject
        messageId
        direction
        sourceRecordId
        messageTimestamp
        snippet
      }
    }
    pagination { total offset limit }
  }
}
"""

# Analytics
EMAIL_VOLUME_ANALYTICS_QUERY = """
query GetEmailVolumeAnalytics($input: GetEmailVolumeAnalyticsInput!) {
  getEmailVolumeAnalytics(input: $input) {
    emailVolumeAnalytics {
      type
      name
      dataCollection {
        labels
        datasets
        breakdown
      }
    }
  }
}
"""

EMAIL_RECIPIENT_ROLES_ANALYTICS_QUERY = """
query GetEmailRecipientRolesAnalytics($input: GetEmailRecipientRolesAnalyticsInput!) {
  getEmailRecipientRolesAnalytics(input: $input) {
    emailRecipientRolesAnalytics {
      type
      name
      dataCollection {
        labels
        datasets
        breakdown
      }
    }
  }
}
"""

# GraphQL Mutations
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
            if (
                preserve_empty_keys
                and key in preserve_empty_keys
                and isinstance(cleaned, list)
                and len(cleaned) == 0
            ):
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
        pruned_list = [
            _prune_empty(item, preserve_empty_keys=preserve_empty_keys) for item in value
        ]
        return [item for item in pruned_list if item is not None]
    return value


def _compact_email(email: dict[str, Any], include_body: bool = False) -> dict[str, Any]:
    # hashedEmailId from fetchEmails, emailId from searchSynclyEmails
    email_id = email.get("hashedEmailId") or email.get("emailId")
    compact = {
        "email_id": email_id,
        "message_id": email.get("messageId"),
        "thread_id": email.get("threadId"),
        "subject": email.get("subject"),
        "direction": email.get("direction"),
        "timestamp": email.get("messageTimestamp"),
        "snippet": email.get("snippet"),
        "source_record_id": email.get("sourceRecordId") or email.get("source"),
        "from": _recipient_emails(email.get("from")),
        "to": _recipient_emails(email.get("to")),
        "cc": _recipient_emails(email.get("cc")),
    }
    if include_body:
        compact["body"] = email.get("body")
    accounts = email.get("accounts")
    if isinstance(accounts, list) and accounts:
        compact["account"] = accounts[0].get("accountName", "")
    return _prune_empty(compact, preserve_empty_keys={"from", "to", "cc"})


def _compact_analytics(analytics_list: list[Any]) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for item in analytics_list:
        if not isinstance(item, dict):
            continue
        dc = item.get("dataCollection") if isinstance(item.get("dataCollection"), dict) else {}
        compact.append({
            "type": item.get("type"),
            "name": item.get("name"),
            "labels": dc.get("labels"),
            "datasets": dc.get("datasets"),
            "breakdown": dc.get("breakdown"),
        })
    return compact


def _compact_thread(thread: dict[str, Any]) -> dict[str, Any]:
    raw_emails = thread.get("emails")
    emails = raw_emails if isinstance(raw_emails, list) else []
    return _prune_empty({
        "thread_id": thread.get("id"),
        "email_count": thread.get("numberOfEmails"),
        "last_email_timestamp": thread.get("lastEmailTimestamp"),
        "emails": [
            _compact_email(email, include_body=False)
            for email in emails
            if isinstance(email, dict)
        ],
    })


async def _resolve_tool_attachments(
    attachments: list[str] | None,
) -> list[dict[str, str]]:
    """Resolve attachment file IDs into GraphQL EmailAttachmentInput payloads."""
    if not attachments:
        return []

    tenant_id = get_tenant_id()
    if not tenant_id:
        raise ToolError(
            "Tenant context is required to resolve email attachments",
            tool_name="emails",
        )

    s3_service = get_s3_service(tenant_id)
    resolved: list[dict[str, str]] = []

    for attachment_ref in attachments:
        file_id = str(attachment_ref or "").strip()
        if not file_id:
            continue

        metadata = await get_attachment_metadata(file_id)
        if not metadata:
            raise ToolError(
                f"Attachment {file_id} not found",
                tool_name="emails",
            )

        s3_key = metadata.get("s3_key")
        if not s3_key:
            raise ToolError(
                f"Attachment {file_id} is missing storage key",
                tool_name="emails",
            )

        content_bytes = await s3_service.download_file(s3_key, return_content=True)
        if not isinstance(content_bytes, (bytes, bytearray)):
            raise ToolError(
                f"Attachment {file_id} content could not be loaded",
                tool_name="emails",
            )

        filename = str(metadata.get("original_name") or file_id)
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        resolved.append(
            {
                "fileId": file_id,
                "name": filename,
                "contentType": content_type,
                "contentBase64": base64.b64encode(content_bytes).decode("utf-8"),
            }
        )

    return resolved


async def _fetch_email_detail(
    email_id: str,
    *,
    include_body: bool = True,
    tool_name: str = "get_email",
) -> dict[str, Any]:
    """Fetch a single email via searchSynclyEmails (by ES _id) + optional body from S3."""
    data = await execute_graphql(
        "SearchEmailById", SEARCH_EMAIL_BY_ID_QUERY,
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
                "GetEmailBody", GET_EMAIL_BODY_QUERY,
                {"bodyS3Key": body_s3_key},
                tool_name=tool_name,
            )
            email["body"] = body_data.get("getEmailBody") if isinstance(body_data, dict) else None

    return email


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="get_email",
    label="Get Email",
    description="Get a specific email by email_id with full details including body, recipients, and metadata.",
    tags=["emails", "read", "graphql"],
    group="Emails",
    icon="gmail",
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
    label="List Emails",
    description="List recent emails with flexible filters (rep, account, sender, recipient, direction, date range).",
    tags=["emails", "search", "filter", "graphql"],
    group="Emails", 
    icon="gmail",
    icon_type="custom",
    source_type="emails",
)
async def emails(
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
    limit: int | None = 100,
    offset: int | None = 0,
) -> dict[str, Any]:
    """
    Fetch emails with flexible DB-backed filters.

    Args:
        rep_ids: Rep scope (`["self"]`, explicit rep IDs, or `["all"]` for managed team).
        account_ids: List of account UUIDs for direct scope.
        account_id: Single-account convenience filter.
        linked_only: When true, only return account-linked emails.
        sender_email: Exact sender email filter.
        recipient_email: Exact recipient email filter (to/cc).
        direction: Direction filter (`INBOUND` or `OUTBOUND`).
        days: Lookback window in days.
        start_date_time: ISO range start.
        end_date_time: ISO range end.
        limit: Result limit (default 100).
        offset: Pagination offset (default 0).
    """
    field_map = {
        "repIds": rep_ids,
        "accountIds": account_ids,
        "linkedOnly": linked_only,
        "accountId": account_id,
        "senderEmail": sender_email,
        "recipientEmail": recipient_email,
        "direction": direction,
        "days": days,
        "startDateTime": start_date_time,
        "endDateTime": end_date_time,
        "limit": limit,
        "offset": offset,
    }
    input_payload = {k: v for k, v in field_map.items() if v is not None}

    response = await execute_graphql(
        "FetchEmails",
        FETCH_EMAILS_QUERY,
        {"input": input_payload},
        tool_name="emails",
    )
    raw_emails = _extract_required_payload(response, "fetchEmails", tool_name="emails")
    if not isinstance(raw_emails, list):
        raise ToolError("Expected fetchEmails to be a list", tool_name="emails")
    compact_emails = [
        _compact_email(email, include_body=False)
        for email in raw_emails
        if isinstance(email, dict)
    ]
    return {
        "emails": compact_emails,
        "count": len(compact_emails),
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_threads",
    label="List Email Threads",
    description="Get email threads for a specific record, similar to how meetings are tracked per account. Useful for CRM integration.",
    tags=["emails", "threads", "records", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
    source_type="emails",
)
async def email_threads(
    record_id: str,
    days: int = 30
) -> dict[str, Any]:
    """
    Get email threads associated with a specific record.

    Args:
        record_id: Integration record UUID to fetch email threads for.
        days: Number of days to look back for emails (default: 30).
    """
    variables = {
        "input": {
            "recordId": record_id,
            "days": days
        }
    }
    response = await execute_graphql(
        "FetchRecordThreads",
        FETCH_RECORD_THREADS_QUERY,
        variables,
        tool_name="email_threads",
    )
    raw_threads = _extract_required_payload(
        response, "fetchRecordThreads", tool_name="email_threads"
    )
    if not isinstance(raw_threads, list):
        raise ToolError(
            "Expected fetchRecordThreads to be a list",
            tool_name="email_threads",
        )
    compact_threads = [
        _compact_thread(thread) for thread in raw_threads if isinstance(thread, dict)
    ]
    return {
        "threads": compact_threads,
        "count": len(compact_threads),
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="account_email_threads",
    label="List Account Email Threads",
    description="Get email threads linked to a specific account (by account UUID), with pagination.",
    tags=["emails", "threads", "accounts", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
    source_type="emails",
)
async def account_email_threads(
    account_id: str,
    offset: int = 0,
    limit: int = 25,
) -> dict[str, Any]:
    """
    Fetch email threads linked to an account (closestRecordUuid), with pagination.

    Args:
        account_id: Account UUID (IntegrationRecord id)
        offset: Pagination offset (default: 0, must be >= 0)
        limit: Pagination limit (default: 25)
    """
    if not account_id or not account_id.strip():
        raise ToolError("account_id is required", tool_name="account_email_threads")

    variables = {"input": {"accountId": account_id.strip(), "offset": offset, "limit": limit}}
    response = await execute_graphql(
        "GetAccountEmailThreads",
        ACCOUNT_EMAIL_THREADS_QUERY,
        variables,
        tool_name="account_email_threads",
    )
    payload = _extract_required_payload(
        response, "getAccountEmailThreads", tool_name="account_email_threads"
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "Expected getAccountEmailThreads to be an object",
            tool_name="account_email_threads",
        )
    raw_threads = payload.get("data")
    if not isinstance(raw_threads, list):
        raise ToolError(
            "Expected getAccountEmailThreads.data to be a list",
            tool_name="account_email_threads",
        )
    compact_threads = [
        _compact_thread(thread) for thread in raw_threads if isinstance(thread, dict)
    ]
    pagination = payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
    result: dict[str, Any] = {
        "threads": compact_threads,
        "count": len(compact_threads),
    }
    pruned_pagination = _prune_empty({
        "total": pagination.get("total"),
        "offset": pagination.get("offset"),
        "limit": pagination.get("limit"),
    })
    if pruned_pagination:
        result["pagination"] = pruned_pagination
    return result


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_volume_analytics",
    label="Email Volume Analytics",
    description="Fetch email volume analytics for a set of records and/or reps.",
    tags=["emails", "analytics", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def email_volume_analytics(
    record_ids: list[str] | None = None,
    rep_ids: list[str] | None = None,
    interval: AnalyticsInterval | None = None,
    timeframe: AnalyticsTimeframe | None = None,
    direction: MessageDirection | None = None,
    view_uuid: str | None = None,
    first_contact_only: bool | None = None,
) -> dict[str, Any]:
    """
    Wrapper for Syncly GraphQL `getEmailVolumeAnalytics`.
    Returns the `Analytic` payload (labels/datasets/breakdown).

    Args:
        record_ids: Optional list of integration record UUIDs to scope analytics.
        rep_ids: Optional list of rep/user IDs to scope analytics.
        interval: Optional bucket interval (monthly, weekly, daily, quarterly, yearly).
        timeframe: Optional timeframe preset (past_week, past_month, past_quarter, past_year).
        direction: Optional message direction filter (INBOUND or OUTBOUND).
        view_uuid: Optional saved view UUID to scope analytics.
        first_contact_only: Optional flag to include only first-contact emails.
    """
    input_payload: dict[str, Any] = {}
    if record_ids is not None:
        input_payload["recordIds"] = record_ids
    if rep_ids is not None:
        input_payload["repIds"] = rep_ids
    if interval is not None:
        input_payload["interval"] = interval
    if timeframe is not None:
        input_payload["timeframe"] = timeframe
    if direction is not None:
        input_payload["direction"] = direction
    if view_uuid is not None:
        input_payload["viewUuid"] = view_uuid
    if first_contact_only is not None:
        input_payload["firstContactOnly"] = first_contact_only

    response = await execute_graphql(
        "GetEmailVolumeAnalytics",
        EMAIL_VOLUME_ANALYTICS_QUERY,
        {"input": input_payload},
        tool_name="email_volume_analytics",
    )
    payload = _extract_required_payload(
        response, "getEmailVolumeAnalytics", tool_name="email_volume_analytics"
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "Expected getEmailVolumeAnalytics to be an object",
            tool_name="email_volume_analytics",
        )
    analytics = payload.get("emailVolumeAnalytics")
    if not isinstance(analytics, list):
        raise ToolError(
            "Expected emailVolumeAnalytics to be a list",
            tool_name="email_volume_analytics",
        )
    compact = _compact_analytics(analytics)
    return {"analytics": compact, "count": len(compact)}


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_recipient_roles_analytics",
    label="Recipient Role Analytics",
    description="Fetch analytics breaking down recipient roles (e.g., internal vs external) for emails.",
    tags=["emails", "analytics", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def email_recipient_roles_analytics(
    record_ids: list[str] | None = None,
    rep_ids: list[str] | None = None,
    interval: AnalyticsInterval | None = None,
    timeframe: AnalyticsTimeframe | None = None,
    view_uuid: str | None = None,
) -> dict[str, Any]:
    """
    Wrapper for Syncly GraphQL `getEmailRecipientRolesAnalytics`.
    Returns the `Analytic` payload (labels/datasets/breakdown).

    Args:
        record_ids: Optional list of integration record UUIDs to scope analytics.
        rep_ids: Optional list of rep/user IDs to scope analytics.
        interval: Optional bucket interval (monthly, weekly, daily, quarterly, yearly).
        timeframe: Optional timeframe preset (past_week, past_month, past_quarter, past_year).
        view_uuid: Optional saved view UUID to scope analytics.
    """
    input_payload: dict[str, Any] = {}
    if record_ids is not None:
        input_payload["recordIds"] = record_ids
    if rep_ids is not None:
        input_payload["repIds"] = rep_ids
    if interval is not None:
        input_payload["interval"] = interval
    if timeframe is not None:
        input_payload["timeframe"] = timeframe
    if view_uuid is not None:
        input_payload["viewUuid"] = view_uuid

    response = await execute_graphql(
        "GetEmailRecipientRolesAnalytics",
        EMAIL_RECIPIENT_ROLES_ANALYTICS_QUERY,
        {"input": input_payload},
        tool_name="email_recipient_roles_analytics",
    )
    payload = _extract_required_payload(
        response,
        "getEmailRecipientRolesAnalytics",
        tool_name="email_recipient_roles_analytics",
    )
    if not isinstance(payload, dict):
        raise ToolError(
            "Expected getEmailRecipientRolesAnalytics to be an object",
            tool_name="email_recipient_roles_analytics",
        )
    analytics = payload.get("emailRecipientRolesAnalytics")
    if not isinstance(analytics, list):
        raise ToolError(
            "Expected emailRecipientRolesAnalytics to be a list",
            tool_name="email_recipient_roles_analytics",
        )
    compact = _compact_analytics(analytics)
    return {"analytics": compact, "count": len(compact)}


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="manage_email",
    label="Manage Email",
    description="Perform common inbox actions in one call: mark read/unread, star/unstar, trash, or restore.",
    tags=["emails", "triage", "manage", "graphql"],
    group="Emails",
    icon="gmail",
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
        action: One of mark_read, mark_unread, star, unstar, trash, restore.
        message_id: Provider message ID (`messageId`) from email/thread tool results.
        record_id: Required for trash/restore actions.
        allow_db_only_when_not_found: Passed to trash/restore fallthrough behavior.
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
        "message": result.get("message") or f"Email {action} succeeded",
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="draft_reply_email",
    label="Draft Reply Email",
    description="Create a reply draft from an existing email_id in one call. Supports reply-all and attachments.",
    tags=["emails", "reply", "draft", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
    source_type="emails",
)
async def draft_reply_email(
    email_id: str,
    body: str,
    reply_all: bool = False,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """
    Create a reply draft from an existing email.

    Args:
        email_id: Email identifier (`email_id`) from email/thread tool results.
        body: Reply body content.
        reply_all: Include original to/cc recipients in cc when true.
        cc: Additional CC recipients (comma-separated).
        bcc: Optional BCC recipients (comma-separated).
        attachments: Optional attachment identifiers (file IDs or names).
    """
    if not email_id or not email_id.strip():
        raise ToolError("email_id is required", tool_name="draft_reply_email")
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="draft_reply_email")

    original_email = await _fetch_email_detail(
        email_id.strip(), include_body=False, tool_name="draft_reply_email",
    )

    to_recipients = _recipient_emails(original_email.get("from"))
    if not to_recipients:
        raise ToolError(
            "Original email has no sender to reply to",
            tool_name="draft_reply_email",
        )

    cc_recipients: list[str] = []
    to_lower = {addr.lower() for addr in to_recipients}
    cc_lower: set[str] = set()
    if reply_all:
        original_cc = _recipient_emails(original_email.get("cc"))
        original_to = _recipient_emails(original_email.get("to"))
        for email in original_to + original_cc:
            email_lower = email.lower()
            if email_lower not in to_lower and email_lower not in cc_lower:
                cc_recipients.append(email)
                cc_lower.add(email_lower)

    if cc and cc.strip():
        for extra in [item.strip() for item in cc.split(",") if item.strip()]:
            extra_lower = extra.lower()
            if extra_lower not in cc_lower and extra_lower not in to_lower:
                cc_recipients.append(extra)
                cc_lower.add(extra_lower)

    original_subject = original_email.get("subject")
    subject = original_subject.strip() if isinstance(original_subject, str) else ""
    if not subject.lower().startswith("re:"):
        subject = f"Re: {subject}" if subject else "Re:"

    variables: dict[str, Any] = {
        "input": {
            "to": ", ".join(to_recipients),
            "subject": subject,
            "body": body.strip(),
        }
    }
    if cc_recipients:
        variables["input"]["cc"] = ", ".join(cc_recipients)
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments

    draft_response = await execute_graphql(
        "CreateEmailDraft",
        CREATE_EMAIL_DRAFT_MUTATION,
        variables,
        tool_name="draft_reply_email",
    )
    draft_result = _extract_required_payload(
        draft_response, "createEmailDraft", tool_name="draft_reply_email"
    )
    if not isinstance(draft_result, dict) or not draft_result.get("success"):
        error_msg = draft_result.get("message", "Unknown error") if isinstance(draft_result, dict) else "No response"
        raise ToolError(
            f"Failed to create reply draft: {error_msg}",
            tool_name="draft_reply_email",
        )

    return _prune_empty({
        "success": True,
        "draft_id": draft_result.get("draft_id"),
        "message": draft_result.get("message", "Reply draft created successfully"),
        "reply_to_email_id": email_id.strip(),
        "to": to_recipients,
        "cc": cc_recipients,
    }, preserve_empty_keys={"to", "cc"})


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="draft_email",
    label="Draft Email",
    description="Create an email draft in your inbox (Gmail or Outlook) that you can review and send later.",
    tags=["emails", "draft", "compose", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def draft_email(
    to: str,
    subject: str,
    body: str,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """
    Create an email draft that appears in your connected email provider's drafts.

    Args:
        to: Recipient email address (required)
        subject: Email subject line (required)
        body: Email body content (required)
        cc: CC recipients (optional, comma-separated)
        bcc: BCC recipients (optional, comma-separated)
        attachments: Optional attachment identifiers (file IDs or names)
    """
    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="draft_email")
    if not subject or not subject.strip():
        raise ToolError("Email subject is required", tool_name="draft_email")
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="draft_email")

    to = to.strip()
    if "@" not in to or "." not in to:
        raise ToolError(f"Invalid email format: {to}", tool_name="draft_email")

    variables: dict[str, Any] = {
        "input": {
            "to": to,
            "subject": subject.strip(),
            "body": body.strip(),
        }
    }
    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments

    response = await execute_graphql(
        "CreateEmailDraft",
        CREATE_EMAIL_DRAFT_MUTATION,
        variables,
        tool_name="draft_email",
    )
    draft_result = _extract_required_payload(
        response, "createEmailDraft", tool_name="draft_email"
    )
    if not isinstance(draft_result, dict) or not draft_result.get("success"):
        error_msg = draft_result.get("message", "Unknown error") if isinstance(draft_result, dict) else "No response"
        raise ToolError(f"Failed to create draft: {error_msg}", tool_name="draft_email")

    return {
        "success": True,
        "draft_id": draft_result.get("draft_id"),
        "message": draft_result.get("message", "Draft created successfully"),
    }


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="send_email",
    label="Send Email",
    description="Send an email via your connected provider (Gmail or Outlook).",
    tags=["emails", "send", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
)
async def send_email(
    to: str,
    subject: str,
    body: str,
    cc: str | None = None,
    bcc: str | None = None,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """
    Send an email using the connected email integration (Google or Microsoft).

    Args:
        to: Recipient email address (required)
        subject: Email subject line (required)
        body: Email body content (required)
        cc: Optional CC recipients (comma-separated email addresses)
        bcc: Optional BCC recipients (comma-separated email addresses)
        attachments: Optional attachment identifiers (file IDs or names)
    """
    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="send_email")
    if not subject or not subject.strip():
        raise ToolError("Email subject is required", tool_name="send_email")
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="send_email")

    to = to.strip()
    if "@" not in to or "." not in to:
        raise ToolError(f"Invalid email format: {to}", tool_name="send_email")

    variables: dict[str, Any] = {
        "input": {
            "to": to,
            "subject": subject.strip(),
            "body": body.strip(),
        }
    }
    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments

    response = await execute_graphql(
        "SendEmail",
        SEND_EMAIL_MUTATION,
        variables,
        tool_name="send_email",
    )
    send_result = _extract_required_payload(
        response, "sendEmail", tool_name="send_email"
    )
    if not isinstance(send_result, dict) or not send_result.get("success"):
        error_msg = send_result.get("message", "Unknown error") if isinstance(send_result, dict) else "No response"
        raise ToolError(f"Failed to send email: {error_msg}", tool_name="send_email")

    return {
        "success": True,
        "message_id": send_result.get("message_id"),
        "message": send_result.get("message") or f"Email sent successfully to {to}",
    }
