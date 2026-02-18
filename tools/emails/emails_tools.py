"""
Email Tools for EmailsAgent

Clean, unified GraphQL-based tools mirroring the meetings tools pattern.
These tools interact with the email endpoints defined in your API's GraphQL schema.
"""

from typing import Any, Literal
import logging
import base64
import mimetypes
from datetime import datetime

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
# Analytics time interval granularity
AnalyticsInterval = Literal["monthly", "weekly", "daily", "quarterly", "yearly"]
# Analytics timeframe presets
AnalyticsTimeframe = Literal["past_week", "past_month", "past_quarter", "past_year"]

# GraphQL Queries
FETCH_EMAILS_QUERY = """
query FetchEmails($input: FetchEmailsInput) {
  fetchEmails(input: $input) {
    id
    threadId
    from {
      id
      email
      closestRecordUuid
    }
    to {
      id
      email
      closestRecordUuid
    }
    cc {
      id
      email
      closestRecordUuid
    }
    subject
    messageId
    direction
    sourceRecordId
    messageTimestamp
    snippet
    body
    createdByUserId
    updatedByUserId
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
      threadId
      from {
        id
        email
        closestRecordUuid
      }
      to {
        id
        email
        closestRecordUuid
      }
      cc {
        id
        email
        closestRecordUuid
      }
      subject
      messageId
      direction
      sourceRecordId
      messageTimestamp
      snippet
      body
      createdByUserId
      updatedByUserId
    }
  }
}
"""

FETCH_EMAIL_QUERY = """
query FetchEmail($messageId: String!) {
  fetchEmail(messageId: $messageId) {
    id
    threadId
    from {
      id
      email
      closestRecordUuid
    }
    to {
      id
      email
      closestRecordUuid
    }
    cc {
      id
      email
      closestRecordUuid
    }
    subject
    messageId
    direction
    sourceRecordId
    messageTimestamp
    snippet
    body
    createdByUserId
    updatedByUserId
  }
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
        threadId
        from {
          id
          email
          closestRecordUuid
        }
        to {
          id
          email
          closestRecordUuid
        }
        cc {
          id
          email
          closestRecordUuid
        }
        subject
        messageId
        direction
        sourceRecordId
        messageTimestamp
        snippet
        body
        createdByUserId
        updatedByUserId
      }
    }
    pagination {
      total
      offset
      limit
    }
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

@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="get_email",
    label="Get Email",
    description="Get a specific email by messageId with full details including body, recipients, and metadata.",
    tags=["emails", "read", "graphql"],
    group="Emails",
    icon="gmail",
    icon_type="custom",
    source_type="emails",
)
async def get_email(message_id: str) -> dict[str, Any]:
    """
    Get an email by messageId with complete details.

    Args:
        message_id: Provider message ID (`messageId`) from email/thread tool results.
    """
    return await execute_graphql(
        "FetchEmail",
        FETCH_EMAIL_QUERY,
        {"messageId": message_id},
        tool_name="get_email",
    )


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="emails",
    label="List Emails",
    description=(
        "List recent emails or, when record_id is provided, return record-linked "
        "email threads for CRM context."
    ),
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
        rep_ids: Optional rep scope (`["self"]`, explicit rep IDs, or `["all"]` for managed team).
        account_ids: Optional list of account UUIDs for direct scope.
        account_id: Optional single-account convenience filter.
            When both `account_ids` and `account_id` are provided, both are passed and the API
            resolves the combined account scope.
        linked_only: When true, only return account-linked emails.
        sender_email: Exact sender email filter.
        recipient_email: Exact recipient email filter (to/cc).
        direction: Optional direction filter (`INBOUND` or `OUTBOUND`).
        days: Optional lookback window in days.
        start_date_time: Optional ISO range start.
        end_date_time: Optional ISO range end.
        limit: Optional result limit (default 100).
        offset: Optional pagination offset (default 0).

    Returns:
        dict: GraphQL result payload
    """
    input_payload: dict[str, Any] = {}
    if rep_ids is not None:
        input_payload["repIds"] = rep_ids
    if account_ids is not None:
        input_payload["accountIds"] = account_ids
    if linked_only is not None:
        input_payload["linkedOnly"] = linked_only
    if account_id is not None:
        input_payload["accountId"] = account_id
    if sender_email is not None:
        input_payload["senderEmail"] = sender_email
    if recipient_email is not None:
        input_payload["recipientEmail"] = recipient_email
    if direction is not None:
        input_payload["direction"] = direction
    if days is not None:
        input_payload["days"] = days
    if start_date_time is not None:
        input_payload["startDateTime"] = start_date_time
    if end_date_time is not None:
        input_payload["endDateTime"] = end_date_time
    if limit is not None:
        input_payload["limit"] = limit
    if offset is not None:
        input_payload["offset"] = offset

    return await execute_graphql(
        "FetchEmails",
        FETCH_EMAILS_QUERY,
        {"input": input_payload},
        tool_name="emails",
    )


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
        days: Number of days to look back for emails (default: 30)
    
    Returns:
        dict: Email threads with metadata and all emails in each thread
    """
    variables = {
        "input": {
            "recordId": record_id,
            "days": days
        }
    }
    return await execute_graphql(
        "FetchRecordThreads",
        FETCH_RECORD_THREADS_QUERY,
        variables,
        tool_name="email_threads",
    )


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
    return await execute_graphql(
        "GetAccountEmailThreads",
        ACCOUNT_EMAIL_THREADS_QUERY,
        variables,
        tool_name="account_email_threads",
    )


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

    return await execute_graphql(
        "GetEmailVolumeAnalytics",
        EMAIL_VOLUME_ANALYTICS_QUERY,
        {"input": input_payload},
        tool_name="email_volume_analytics",
    )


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

    return await execute_graphql(
        "GetEmailRecipientRolesAnalytics",
        EMAIL_RECIPIENT_ROLES_ANALYTICS_QUERY,
        {"input": input_payload},
        tool_name="email_recipient_roles_analytics",
    )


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
    
    Returns:
        dict: Draft creation result with draft ID
    """
    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="draft_email")
    
    if not subject or not subject.strip():
        raise ToolError("Email subject is required", tool_name="draft_email")
        
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="draft_email")
    
    # Basic email validation
    def validate_email_format(email: str) -> bool:
        return "@" in email and "." in email
    
    if not validate_email_format(to.strip()):
        raise ToolError(f"Invalid email format: {to}", tool_name="draft_email")
    
    variables = {
        "input": {
            "to": to.strip(),
            "subject": subject.strip(),
            "body": body.strip()
        }
    }
    
    # Add optional CC/BCC if provided
    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments
    
    logger.info(f"Creating email draft for {to} with subject: {subject}")
    
    try:
        data = await execute_graphql(
            "CreateEmailDraft",
            CREATE_EMAIL_DRAFT_MUTATION,
            variables,
            tool_name="draft_email",
        )
        
        # Handle both wrapped and unwrapped GraphQL responses
        draft_result = None
        if "createEmailDraft" in data:
            draft_result = data["createEmailDraft"]
        elif "data" in data and "createEmailDraft" in data["data"]:
            draft_result = data["data"]["createEmailDraft"]
        
        if draft_result and draft_result.get("success"):
            # Return a consistent, LLM-friendly shape.
            # Keep backward-compatible keys where possible.
            to_list = [e.strip() for e in (to or "").split(",") if e.strip()]
            cc_list = [e.strip() for e in (cc or "").split(",") if e.strip()] if cc else []
            bcc_list = [e.strip() for e in (bcc or "").split(",") if e.strip()] if bcc else []

            return {
                "success": True,
                "message": draft_result.get("message", "Draft created successfully"),
                "draft_id": draft_result.get("draft_id"),
                "draft_created": True,
                # Back-compat for any consumers expecting this flag name
                "provider_draft_created": True,
                "draft": {
                    "to": to_list,
                    "subject": subject.strip(),
                    "body": body.strip(),
                    "cc": cc_list,
                    "bcc": bcc_list,
                    "status": "draft",
                    "draft_id": draft_result.get("draft_id"),
                    "created_at": datetime.now().isoformat()
                }
            }
        else:
            error_msg = draft_result.get("message", "Unknown error") if draft_result else "No response from server"
            return {
                "success": False,
                "message": f"Failed to create draft: {error_msg}",
                "draft_id": None,
                "draft_created": False,
                "provider_draft_created": False,
            }
            
    except Exception as e:
        logger.error(f"Error creating email draft: {str(e)}")
        raise ToolError(f"Failed to create email draft: {str(e)}", tool_name="draft_email")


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
    
    Returns:
        dict: Send result with provider response
    """
    if not to or not to.strip():
        raise ToolError("Recipient email address is required", tool_name="send_email")
    
    if not subject or not subject.strip():
        raise ToolError("Email subject is required", tool_name="send_email")
        
    if not body or not body.strip():
        raise ToolError("Email body content is required", tool_name="send_email")
    
    # Basic email validation
    to = to.strip()
    if "@" not in to or "." not in to:
        raise ToolError(f"Invalid email format: {to}", tool_name="send_email")
    
    variables = {
        "input": {
            "to": to,
            "subject": subject.strip(),
            "body": body.strip()
        }
    }

    if cc and cc.strip():
        variables["input"]["cc"] = cc.strip()
    if bcc and bcc.strip():
        variables["input"]["bcc"] = bcc.strip()
    cleaned_attachments = await _resolve_tool_attachments(attachments)
    if cleaned_attachments:
        variables["input"]["attachments"] = cleaned_attachments
    
    logger.info(f"Sending email to {to} with subject: {subject}")
    
    try:
        data = await execute_graphql(
            "SendEmail",
            SEND_EMAIL_MUTATION,
            variables,
            tool_name="send_email",
        )
        
        # Handle both wrapped and unwrapped GraphQL responses
        send_result = None
        if "sendEmail" in data:
            send_result = data["sendEmail"]
        elif "data" in data and "sendEmail" in data["data"]:
            send_result = data["data"]["sendEmail"]

        if isinstance(send_result, dict) and send_result.get("success"):
            return {
                "success": True,
                "message": send_result.get("message") or f"Email sent successfully to {to}",
                "message_id": send_result.get("message_id"),
                "details": {
                    "recipient": to,
                    "subject": subject.strip(),
                    "cc": cc.strip() if cc else None,
                    "bcc": bcc.strip() if bcc else None,
                    "attachments": cleaned_attachments or None,
                    "sent_at": datetime.now().isoformat()
                }
            }
        else:
            error_msg = None
            if isinstance(send_result, dict):
                error_msg = send_result.get("message")
            return {
                "success": False,
                "message": error_msg or "Failed to send email - unknown error",
                "message_id": send_result.get("message_id") if isinstance(send_result, dict) else None,
                "details": {
                    "recipient": to,
                    "subject": subject.strip()
                }
            }
            
    except Exception as e:
        logger.error(f"Error sending email: {str(e)}")
        raise ToolError(f"Failed to send email: {str(e)}", tool_name="send_email")
