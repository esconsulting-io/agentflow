"""
Email Management Endpoints

This module provides REST API endpoints for email operations:
- POST /emails/draft - Create an email draft (Gmail/Outlook); may return a Gmail open URL
- POST /emails/send - Send an email (Gmail/Outlook)
- POST /emails/query - Query emails using fetchEmails filters
"""

import logging
import base64
import mimetypes
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from framework.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.attachments import get_attachment_metadata
from framework.services.s3_service import get_s3_service
from tools.graphql.client_singleton import get_graphql_client
logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/emails",
    tags=["emails"],
)


# ---------------------------------------------------------------------------
# GraphQL queries & mutations
# ---------------------------------------------------------------------------

def _build_fetch_emails_query(*, include_snippet: bool) -> str:
    snippet_field = "\n    snippet" if include_snippet else ""
    return f"""
query FetchEmails($input: FetchEmailsInput) {{
  fetchEmails(input: $input) {{
    id
    messageId
    subject{snippet_field}
    messageTimestamp
    direction
    from {{
      email
    }}
    to {{
      email
    }}
  }}
}}
"""

FETCH_RELATED_EMAILS_QUERY = _build_fetch_emails_query(include_snippet=True)
FETCH_RELATED_EMAILS_TIMELINE_QUERY = _build_fetch_emails_query(include_snippet=False)

CREATE_EMAIL_DRAFT_MUTATION = """
mutation CreateEmailDraft($input: CreateEmailDraftInput!) {
  createEmailDraft(input: $input) {
    success
    draft_id
    message
  }
}
"""

SEND_EMAIL_MUTATION = """
mutation SendEmail($input: SendEmailInput!) {
  sendEmail(input: $input) {
    success
    message_id
    message
  }
}
"""

class RelatedEmailRecipient(BaseModel):
    email: str | None = None


def normalize_ids(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [value.strip() for value in values if isinstance(value, str) and value.strip()]


def normalize_emails(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [
        value.strip().lower()
        for value in values
        if isinstance(value, str) and value.strip()
    ]


class CreateDraftRequest(BaseModel):
    """Request to create an email draft"""
    to: str = Field(..., description="Recipient email address")
    subject: str = Field(..., description="Email subject line")
    body: str = Field(..., description="Email body content (can be HTML)")
    cc: str | None = Field(None, description="CC recipients (comma-separated)")
    bcc: str | None = Field(None, description="BCC recipients (comma-separated)")
    attachments: list[str | dict[str, Any]] | None = Field(
        default=None,
        description="Attachment refs as file_id strings or objects with file_id/name",
    )


class CreateDraftResponse(BaseModel):
    """Response after creating an email draft"""
    success: bool = Field(..., description="Whether draft was created successfully")
    draft_id: str | None = Field(None, description="Gmail draft ID")
    gmail_url: str | None = Field(None, description="URL to open draft in Gmail")
    message: str = Field(..., description="Status message")


class SendEmailRequest(BaseModel):
    """Request to send an email"""
    to: str = Field(..., description="Recipient email address")
    subject: str = Field(..., description="Email subject line")
    body: str = Field(..., description="Email body content (can be HTML)")
    cc: str | None = Field(None, description="CC recipients (comma-separated)")
    bcc: str | None = Field(None, description="BCC recipients (comma-separated)")
    attachments: list[str | dict[str, Any]] | None = Field(
        default=None,
        description="Attachment refs as file_id strings or objects with file_id/name",
    )


class SendEmailResponse(BaseModel):
    """Response after sending an email"""
    success: bool = Field(..., description="Whether email was sent successfully")
    message_id: str | None = Field(None, description="Provider message ID (if available)")
    message: str = Field(..., description="Status message")


async def _resolve_attachments_for_graphql(
    attachments: list[str | dict[str, Any]] | None,
    tenant_name: str,
) -> list[dict[str, str]]:
    if not attachments:
        return []

    resolved: list[dict[str, str]] = []
    s3_service = get_s3_service(tenant_name)

    for attachment in attachments:
        file_id = ""
        declared_name = ""
        if isinstance(attachment, str):
            file_id = attachment.strip()
        elif isinstance(attachment, dict):
            file_id = str(attachment.get("file_id") or "").strip()
            declared_name = str(attachment.get("name") or "").strip()

        if not file_id:
            raise HTTPException(status_code=400, detail="Attachment file_id is required")

        metadata = await get_attachment_metadata(file_id, tenant=tenant_name)
        if not metadata:
            raise HTTPException(status_code=400, detail=f"Attachment {file_id} not found")

        s3_key = metadata.get("s3_key")
        if not s3_key:
            raise HTTPException(
                status_code=400,
                detail=f"Attachment {file_id} is missing storage key",
            )

        content_bytes = await s3_service.download_file(s3_key, return_content=True)
        if not isinstance(content_bytes, (bytes, bytearray)):
            raise HTTPException(
                status_code=500,
                detail=f"Attachment {file_id} content could not be loaded",
            )

        name = declared_name or str(metadata.get("original_name") or file_id)
        content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        content_base64 = base64.b64encode(content_bytes).decode("utf-8")

        resolved.append(
            {
                "fileId": file_id,
                "name": name,
                "contentType": content_type,
                "contentBase64": content_base64,
            }
        )

    return resolved


class RelatedEmail(BaseModel):
    id: str
    message_id: str
    subject: str | None = None
    snippet: str | None = None
    message_timestamp: str | None = None
    direction: str | None = None
    from_recipients: list[RelatedEmailRecipient] = Field(default_factory=list)
    to_recipients: list[RelatedEmailRecipient] = Field(default_factory=list)


class EmailQueryRequest(BaseModel):
    account_id: str | None = None
    account_ids: list[str] | None = None
    sender_email: str | None = None
    sender_emails: list[str] | None = None
    recipient_email: str | None = None
    recipient_emails: list[str] | None = None
    days: int = Field(default=60, ge=1, le=365)
    limit: int = Field(default=20, ge=1, le=100)
    direction: str | None = None
    offset: int = Field(default=0, ge=0)


def _map_fetch_email_row(item: dict[str, Any]) -> RelatedEmail:
    message_id = str(item.get("messageId") or "").strip()
    if not message_id:
        raise ValueError(f"fetchEmails row missing messageId (id={item.get('id')})")

    return RelatedEmail(
        id=str(item.get("id") or ""),
        message_id=message_id,
        subject=item.get("subject"),
        snippet=item.get("snippet"),
        message_timestamp=item.get("messageTimestamp"),
        direction=item.get("direction"),
        from_recipients=[
            RelatedEmailRecipient(email=recipient.get("email"))
            for recipient in (item.get("from") or [])
            if isinstance(recipient, dict)
        ],
        to_recipients=[
            RelatedEmailRecipient(email=recipient.get("email"))
            for recipient in (item.get("to") or [])
            if isinstance(recipient, dict)
        ],
    )


@router.post("/draft", response_model=CreateDraftResponse)
async def create_email_draft(
    request: CreateDraftRequest,
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """
    Create an email draft via the user's connected email provider.
    
    This endpoint:
    1. Creates a draft in the user's connected email account (Gmail or Outlook)
    2. Returns the draft ID
    3. For Gmail, provides a URL to open the draft directly
    
    The frontend can then show an "Open Draft" button with the returned URL (Gmail only).
    """
    try:
        # Validate inputs
        if not request.to or not request.to.strip():
            raise HTTPException(status_code=400, detail="Recipient email is required")
        
        if not request.subject or not request.subject.strip():
            raise HTTPException(status_code=400, detail="Email subject is required")
        
        if not request.body or not request.body.strip():
            raise HTTPException(status_code=400, detail="Email body is required")
        
        # Get GraphQL client
        client = await get_graphql_client()
        if client is None:
            raise HTTPException(status_code=503, detail="Email service not available")
        
        # Build variables - only include cc/bcc if they have actual values
        variables = {
            "input": {
                "to": request.to.strip(),
                "subject": request.subject.strip(),
                "body": request.body.strip()
            }
        }
        
        # Add optional fields ONLY if they have non-empty values
        # GraphQL requires omitting fields, not sending empty strings
        if request.cc and request.cc.strip():
            variables["input"]["cc"] = request.cc.strip()
        if request.bcc and request.bcc.strip():
            variables["input"]["bcc"] = request.bcc.strip()
        resolved_attachments = await _resolve_attachments_for_graphql(
            request.attachments,
            current_user.tenant_name,
        )
        if resolved_attachments:
            variables["input"]["attachments"] = resolved_attachments
        
        logger.info(f"Creating email draft for {request.to} with subject: {request.subject}")
        
        # Execute GraphQL mutation
        data = await client.execute(
            "CreateEmailDraft",
            CREATE_EMAIL_DRAFT_MUTATION,
            variables=variables,
            profile="default",
            bearer_token_override=credentials.credentials if credentials else None,
        )
        
        # Parse response
        draft_result = None
        if "createEmailDraft" in data:
            draft_result = data["createEmailDraft"]
        elif "data" in data and "createEmailDraft" in data["data"]:
            draft_result = data["data"]["createEmailDraft"]
        
        if draft_result and draft_result.get("success"):
            draft_id = draft_result.get("draft_id")
            
            # Construct Gmail URL
            # Note: Gmail draft URLs use the format:
            # https://mail.google.com/mail/u/0/#drafts?compose=<draft_id>
            gmail_url = None
            if draft_id:
                gmail_url = f"https://mail.google.com/mail/u/0/#drafts?compose={draft_id}"
            
            return CreateDraftResponse(
                success=True,
                draft_id=draft_id,
                gmail_url=gmail_url,
                message=draft_result.get("message", "Draft created successfully")
            )
        else:
            error_msg = draft_result.get("message", "Unknown error") if draft_result else "No response from server"
            return CreateDraftResponse(
                success=False,
                draft_id=None,
                gmail_url=None,
                message=f"Failed to create draft: {error_msg}"
            )
    
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Error creating draft for recipient=%s subject=%s",
            request.to,
            request.subject,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to create email draft")


@router.post("/send", response_model=SendEmailResponse)
async def send_email(
    request: SendEmailRequest,
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """
    Send an email immediately via the connected provider.
    
    This bypasses the draft step and sends the email directly.
    """
    try:
        # Validate inputs
        if not request.to or not request.to.strip():
            raise HTTPException(status_code=400, detail="Recipient email is required")
        
        if not request.subject or not request.subject.strip():
            raise HTTPException(status_code=400, detail="Email subject is required")
        
        if not request.body or not request.body.strip():
            raise HTTPException(status_code=400, detail="Email body is required")
        
        # Get GraphQL client
        client = await get_graphql_client()
        if client is None:
            raise HTTPException(status_code=503, detail="Email service not available")
        
        # Build variables - only include cc/bcc if they have actual values
        variables = {
            "input": {
                "to": request.to.strip(),
                "subject": request.subject.strip(),
                "body": request.body.strip()
            }
        }
        
        # Add optional fields ONLY if they have non-empty values
        # GraphQL requires omitting fields, not sending empty strings
        if request.cc and request.cc.strip():
            variables["input"]["cc"] = request.cc.strip()
        if request.bcc and request.bcc.strip():
            variables["input"]["bcc"] = request.bcc.strip()
        resolved_attachments = await _resolve_attachments_for_graphql(
            request.attachments,
            current_user.tenant_name,
        )
        if resolved_attachments:
            variables["input"]["attachments"] = resolved_attachments
        
        logger.info(f"Sending email to {request.to} with subject: {request.subject}")
        
        # Execute GraphQL mutation
        data = await client.execute(
            "SendEmail",
            SEND_EMAIL_MUTATION,
            variables=variables,
            profile="default",
            bearer_token_override=credentials.credentials if credentials else None,
        )
        
        # Parse response
        send_result = None
        if "sendEmail" in data:
            send_result = data["sendEmail"]
        elif "data" in data and "sendEmail" in data["data"]:
            send_result = data["data"]["sendEmail"]

        if isinstance(send_result, dict) and send_result.get("success"):
            return SendEmailResponse(
                success=True,
                message_id=send_result.get("message_id"),
                message=send_result.get("message") or f"Email sent successfully to {request.to}"
            )
        else:
            message = None
            message_id = None
            if isinstance(send_result, dict):
                message = send_result.get("message")
                message_id = send_result.get("message_id")
            return SendEmailResponse(
                success=False,
                message_id=message_id,
                message=message or "Failed to send email"
            )
    
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Error sending email to recipient=%s subject=%s",
            request.to,
            request.subject,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to send email")


@router.post("/query", response_model=list[RelatedEmail])
async def query_emails(
    request: EmailQueryRequest,
    _current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Fetch emails using flexible filters backed by GraphQL fetchEmails."""
    account_ids = normalize_ids(request.account_ids)
    if request.account_id and request.account_id.strip():
        account_ids.append(request.account_id.strip())
    account_ids = list(dict.fromkeys(account_ids))

    recipient_emails = normalize_emails(request.recipient_emails)
    if request.recipient_email and request.recipient_email.strip():
        recipient_emails.append(request.recipient_email.strip().lower())
    recipient_emails = list(dict.fromkeys(recipient_emails))

    sender_emails = normalize_emails(request.sender_emails)
    if request.sender_email and request.sender_email.strip():
        sender_emails.append(request.sender_email.strip().lower())
    sender_emails = list(dict.fromkeys(sender_emails))

    if not account_ids and not recipient_emails and not sender_emails:
        raise HTTPException(
            status_code=400,
            detail="At least one of account_id(s), recipient_email(s), or sender_email(s) is required",
        )

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Email service not available")

    try:
        base_input: dict[str, object] = {
            "days": request.days,
            "limit": request.limit,
            "offset": request.offset,
        }
        if request.direction and request.direction.strip():
            base_input["direction"] = request.direction.strip().upper()

        if account_ids:
            base_input["accountIds"] = account_ids

        merged: dict[str, RelatedEmail] = {}

        async def execute_and_merge(fetch_input: dict[str, object]) -> None:
            result = await client.execute(
                "FetchEmails",
                FETCH_RELATED_EMAILS_QUERY,
                variables={"input": fetch_input},
                profile="default",
                bearer_token_override=credentials.credentials if credentials else None,
            )
            payload = result.get("fetchEmails")
            if payload is None and isinstance(result.get("data"), dict):
                payload = result["data"].get("fetchEmails")
            if not isinstance(payload, list):
                return

            for item in payload:
                mapped = _map_fetch_email_row(item)
                if mapped.message_id:
                    merged[mapped.message_id] = mapped

        # Account-scoped emails
        if account_ids:
            await execute_and_merge(dict(base_input))

        # Recipient-scoped emails
        for recipient_email in recipient_emails:
            scoped_input = dict(base_input)
            scoped_input["recipientEmail"] = recipient_email
            await execute_and_merge(scoped_input)

        # Sender-scoped emails
        for sender_email in sender_emails:
            scoped_input = dict(base_input)
            scoped_input["senderEmail"] = sender_email
            await execute_and_merge(scoped_input)

        results = list(merged.values())
        results.sort(
            key=lambda email: email.message_timestamp or "",
            reverse=True,
        )
        return results[: request.limit]
    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Error fetching related emails account_ids=%s recipient_emails=%s sender_emails=%s",
            account_ids,
            recipient_emails,
            sender_emails,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to fetch related emails")

