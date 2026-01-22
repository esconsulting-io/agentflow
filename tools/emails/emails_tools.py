"""
Email Tools for EmailsAgent

Clean, unified GraphQL-based tools mirroring the meetings tools pattern.
These tools interact with the email endpoints defined in your API's GraphQL schema.
"""

from typing import Any, Literal
import logging
from datetime import datetime

from framework.decorators import tool
from framework.base_client import depends_on_client
from framework.context.tool_context import get_bearer_token
from framework.exceptions import ToolError
from tools.graphql.client_singleton import get_graphql_client

# Use dynamic agent name for consistency
EMAILS_AGENT_NAME = "EmailsAgent"

logger = logging.getLogger(__name__)

# Email direction for filtering
MessageDirection = Literal["INBOUND", "OUTBOUND"]
# Analytics time interval granularity
AnalyticsInterval = Literal["monthly", "weekly", "daily", "quarterly", "yearly"]

# GraphQL Queries
FETCH_EMAILS_QUERY = """
query FetchEmails {
  fetchEmails {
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

@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="emails",
    description="Fetch recent emails",
    tags=["emails", "search", "filter", "graphql"],
    group="Emails", 
    icon="gmail",
    icon_type="custom",
    source_type="emails",
)
async def emails(
    record_id: str | None = None,
) -> dict[str, Any]:
    """
    Fetch recent emails.

    - If `record_id` is provided, calls `fetchRecordThreads(input: {recordId, days})`.
    - Otherwise, calls `fetchEmails`.

    Args:
        record_id: Record UUID to fetch record-linked email threads for (optional)
    
    Returns:
        dict: GraphQL result payload
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="emails")
    
    # If querying for a specific record, use the threads endpoint
    if record_id:
        variables = {
            "input": {
                "recordId": record_id,
                "days": 30
            }
        }
        
        logger.info(f"Fetching email threads for record {record_id}")
        bearer_token = get_bearer_token()
        return await client.execute(
            "FetchRecordThreads",
            FETCH_RECORD_THREADS_QUERY,
            variables=variables,
            profile="default",
            bearer_token_override=bearer_token
        )

    bearer_token = get_bearer_token()
    return await client.execute(
        "FetchEmails",
        FETCH_EMAILS_QUERY,
        variables=None,
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_threads",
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
        record_id: The ID of the record to fetch email threads for
        days: Number of days to look back for emails (default: 30)
    
    Returns:
        dict: Email threads with metadata and all emails in each thread
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="email_threads")
    
    variables = {
        "input": {
            "recordId": record_id,
            "days": days
        }
    }
    
    bearer_token = get_bearer_token()
    data = await client.execute(
        "FetchRecordThreads",
        FETCH_RECORD_THREADS_QUERY,
        variables=variables,
        profile="default",
        bearer_token_override=bearer_token
    )
    return data


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="account_email_threads",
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
        offset: Pagination offset (default: 0)
        limit: Pagination limit (default: 25)
    """
    if not account_id or not account_id.strip():
        raise ToolError("account_id is required", tool_name="account_email_threads")

    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="account_email_threads")

    variables = {"input": {"accountId": account_id.strip(), "offset": offset, "limit": limit}}
    bearer_token = get_bearer_token()
    return await client.execute(
        "GetAccountEmailThreads",
        ACCOUNT_EMAIL_THREADS_QUERY,
        variables=variables,
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_volume_analytics",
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
    timeframe: str | None = None,
    direction: MessageDirection | None = None,
    view_uuid: str | None = None,
    first_contact_only: bool | None = None,
) -> dict[str, Any]:
    """
    Wrapper for Syncly GraphQL `getEmailVolumeAnalytics`.
    Returns the `Analytic` payload (labels/datasets/breakdown).
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="email_volume_analytics")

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

    bearer_token = get_bearer_token()
    return await client.execute(
        "GetEmailVolumeAnalytics",
        EMAIL_VOLUME_ANALYTICS_QUERY,
        variables={"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="email_recipient_roles_analytics",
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
    timeframe: str | None = None,
    view_uuid: str | None = None,
) -> dict[str, Any]:
    """
    Wrapper for Syncly GraphQL `getEmailRecipientRolesAnalytics`.
    Returns the `Analytic` payload (labels/datasets/breakdown).
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="email_recipient_roles_analytics")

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

    bearer_token = get_bearer_token()
    return await client.execute(
        "GetEmailRecipientRolesAnalytics",
        EMAIL_RECIPIENT_ROLES_ANALYTICS_QUERY,
        variables={"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent=EMAILS_AGENT_NAME,
    name="draft_email",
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
) -> dict[str, Any]:
    """
    Create an email draft that appears in your connected email provider's drafts.
    
    Args:
        to: Recipient email address (required)
        subject: Email subject line (required)  
        body: Email body content (required)
        cc: CC recipients (optional, comma-separated)
        bcc: BCC recipients (optional, comma-separated)
    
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
    
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="draft_email")
    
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
    
    logger.info(f"Creating email draft for {to} with subject: {subject}")
    
    try:
        bearer_token = get_bearer_token()
        data = await client.execute(
            "CreateEmailDraft",
            CREATE_EMAIL_DRAFT_MUTATION,
            variables=variables,
            profile="default",
            bearer_token_override=bearer_token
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
) -> dict[str, Any]:
    """
    Send an email using the connected email integration (Google or Microsoft).
    
    Args:
        to: Recipient email address (required)
        subject: Email subject line (required)
        body: Email body content (required)
    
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
    
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="send_email")
    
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
    
    logger.info(f"Sending email to {to} with subject: {subject}")
    
    try:
        bearer_token = get_bearer_token()
        data = await client.execute(
            "SendEmail",
            SEND_EMAIL_MUTATION,
            variables=variables,
            profile="default",
            bearer_token_override=bearer_token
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
