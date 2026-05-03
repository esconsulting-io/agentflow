"""
Email Management Endpoints

This module provides REST API endpoints for email operations:
- POST /emails/draft - Create an email draft (Gmail/Outlook); may return a Gmail open URL
- POST /emails/send - Send an email (Gmail/Outlook)
- POST /emails/query - Query emails using searchSynclyEmails filters

AI-assisted drafting endpoints (``/emails/draft-reply``, ``/emails/draft-email``)
live in the sibling ``email_ai_drafting`` module under the same ``/emails`` prefix.
"""

import asyncio
import base64
import mimetypes
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.middleware.auth0_middleware import Auth0User, get_current_user, security
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.logging.enhanced_logger import get_logger
from framework.services.graphql_client import get_graphql_client
from framework.services.s3_service import get_s3_service

logger = get_logger()

router = APIRouter(
    prefix="/emails",
    tags=["emails"],
)


# ---------------------------------------------------------------------------
# GraphQL queries & mutations
# ---------------------------------------------------------------------------


def _build_fetch_emails_query(*, include_snippet: bool) -> str:
    snippet_field = "\n      preview" if include_snippet else ""
    return f"""
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {{
  searchSynclyEmails(input: $input) {{
    data {{
      emailId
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
    pagination {{ total offset limit }}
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


def normalize_emails(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [value.strip().lower() for value in values if isinstance(value, str) and value.strip()]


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
    inReplyTo: str | None = Field(None, description="Message-ID of the email being replied to")
    references: str | None = Field(None, description="Space-separated Message-IDs for threading")
    threadId: str | None = Field(None, description="Provider thread ID for threading")
    forwardedMessageId: str | None = Field(None, description="Provider message ID of the email to forward")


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
    inReplyTo: str | None = Field(None, description="Message-ID of the email being replied to")
    references: str | None = Field(None, description="Space-separated Message-IDs for threading")
    threadId: str | None = Field(None, description="Provider thread ID for threading")
    forwardedMessageId: str | None = Field(None, description="Provider message ID of the email to forward")


class SendEmailResponse(BaseModel):
    """Response after sending an email"""

    success: bool = Field(..., description="Whether email was sent successfully")
    message_id: str | None = Field(None, description="Provider message ID (if available)")
    message: str = Field(..., description="Status message")


async def _resolve_attachments_for_graphql(
    attachments: list[str | dict[str, Any]] | None,
    current_user: Auth0User,
) -> list[dict[str, str]]:
    if not attachments:
        return []

    # Parse attachment refs (sync) and validate file_ids
    parsed: list[tuple[str, str]] = []  # (file_id, declared_name)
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
        parsed.append((file_id, declared_name))

    # Fetch metadata + download pipelined per attachment, bounded concurrency
    tenant_name = current_user.tenant_name
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve_one(file_id: str, declared_name: str) -> dict[str, str]:
        async with sem:
            try:
                metadata = await get_authorized_attachment_metadata(file_id, current_user)
            except HTTPException as exc:
                if exc.status_code == 404:
                    raise HTTPException(status_code=400, detail=f"Attachment {file_id} not found") from exc
                raise
            s3_key = metadata.get("s3_key")
            if not s3_key:
                raise HTTPException(status_code=400, detail=f"Attachment {file_id} is missing storage key")

            s3_service = get_s3_service(tenant_name)
            content_bytes = await s3_service.download_file(s3_key, return_content=True)
            if not isinstance(content_bytes, (bytes, bytearray)):
                raise HTTPException(status_code=500, detail=f"Attachment {file_id} content could not be loaded")

            name = declared_name or str(metadata.get("original_name") or file_id)
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            content_base64 = base64.b64encode(content_bytes).decode("utf-8")
            return {"fileId": file_id, "name": name, "contentType": content_type, "contentBase64": content_base64}

    results = await asyncio.gather(
        *(_resolve_one(fid, dname) for fid, dname in parsed),
        return_exceptions=True,
    )
    # Re-raise the first error (all coroutines have completed)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return [r for r in results if not isinstance(r, BaseException)]


def _validate_email_request(request: CreateDraftRequest | SendEmailRequest) -> None:
    if not request.to or not request.to.strip():
        raise HTTPException(status_code=400, detail="Recipient email is required")
    is_forward = bool(request.forwardedMessageId and request.forwardedMessageId.strip())
    if not is_forward:
        if not request.subject or not request.subject.strip():
            raise HTTPException(status_code=400, detail="Email subject is required")
        if not request.body or not request.body.strip():
            raise HTTPException(status_code=400, detail="Email body is required")


async def _build_email_mutation_variables(
    request: CreateDraftRequest | SendEmailRequest,
    current_user: Auth0User,
) -> dict[str, dict[str, Any]]:
    payload: dict[str, Any] = {
        "to": request.to.strip(),
        "subject": request.subject.strip() if request.subject else "",
        "body": request.body.strip() if request.body else "",
    }
    if request.cc and request.cc.strip():
        payload["cc"] = request.cc.strip()
    if request.bcc and request.bcc.strip():
        payload["bcc"] = request.bcc.strip()
    resolved_attachments = await _resolve_attachments_for_graphql(request.attachments, current_user)
    if resolved_attachments:
        payload["attachments"] = resolved_attachments
    if request.inReplyTo and request.inReplyTo.strip():
        payload["inReplyTo"] = request.inReplyTo.strip()
    if request.references and request.references.strip():
        payload["references"] = request.references.strip()
    if request.threadId and request.threadId.strip():
        payload["threadId"] = request.threadId.strip()
    if request.forwardedMessageId and request.forwardedMessageId.strip():
        payload["forwardedMessageId"] = request.forwardedMessageId.strip()
    return {"input": payload}


def _extract_graphql_result(data: Any, key: str) -> Any:
    if not isinstance(data, dict):
        return None
    result = data.get(key)
    if result is not None:
        return result
    nested = data.get("data")
    return nested.get(key) if isinstance(nested, dict) else None


async def _execute_email_mutation(
    *,
    operation_name: str,
    mutation: str,
    result_key: str,
    variables: dict[str, dict[str, Any]],
    credentials: HTTPAuthorizationCredentials | None,
) -> Any:
    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Email service not available")
    data = await client.execute(
        operation_name,
        mutation,
        variables=variables,
        profile="default",
        bearer_token_override=credentials.credentials if credentials else None,
    )
    return _extract_graphql_result(data, result_key)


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
        raise ValueError(f"searchSynclyEmails row missing messageId (emailId={item.get('emailId')})")

    return RelatedEmail(
        id=str(item.get("emailId") or item.get("id") or ""),
        message_id=message_id,
        subject=item.get("subject"),
        snippet=item.get("preview"),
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
    """Create an email draft via the connected provider."""
    try:
        _validate_email_request(request)
        variables = await _build_email_mutation_variables(request, current_user)
        logger.info(f"Creating email draft for {request.to} with subject: {request.subject}")
        draft_result = await _execute_email_mutation(
            operation_name="CreateEmailDraft",
            mutation=CREATE_EMAIL_DRAFT_MUTATION,
            result_key="createEmailDraft",
            variables=variables,
            credentials=credentials,
        )

        draft_result_dict = draft_result if isinstance(draft_result, dict) else None

        if draft_result_dict and draft_result_dict.get("success"):
            draft_id = draft_result_dict.get("draft_id")
            gmail_url = f"https://mail.google.com/mail/u/0/#drafts?compose={draft_id}" if draft_id else None

            return CreateDraftResponse(
                success=True,
                draft_id=draft_id,
                gmail_url=gmail_url,
                message=draft_result_dict.get("message", "Draft created successfully"),
            )
        else:
            error_msg = (
                draft_result_dict.get("message", "Unknown error") if draft_result_dict else "No response from server"
            )
            return CreateDraftResponse(
                success=False, draft_id=None, gmail_url=None, message=f"Failed to create draft: {error_msg}"
            )

    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Error creating email draft",
            data={"recipient": request.to, "subject": request.subject},
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to create email draft") from None


@router.post("/send", response_model=SendEmailResponse)
async def send_email(
    request: SendEmailRequest,
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Send an email immediately via the connected provider."""
    try:
        _validate_email_request(request)
        variables = await _build_email_mutation_variables(request, current_user)
        logger.info(f"Sending email to {request.to} with subject: {request.subject}")
        send_result = await _execute_email_mutation(
            operation_name="SendEmail",
            mutation=SEND_EMAIL_MUTATION,
            result_key="sendEmail",
            variables=variables,
            credentials=credentials,
        )

        if isinstance(send_result, dict) and send_result.get("success"):
            return SendEmailResponse(
                success=True,
                message_id=send_result.get("message_id"),
                message=send_result.get("message") or f"Email sent successfully to {request.to}",
            )
        message_id = send_result.get("message_id") if isinstance(send_result, dict) else None
        message = send_result.get("message") if isinstance(send_result, dict) else None
        return SendEmailResponse(success=False, message_id=message_id, message=message or "Failed to send email")

    except HTTPException:
        raise
    except Exception:
        logger.error(
            "Error sending email",
            data={"recipient": request.to, "subject": request.subject},
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to send email") from None


@router.post("/query", response_model=list[RelatedEmail])
async def query_emails(
    request: EmailQueryRequest,
    _current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Fetch emails using flexible filters backed by GraphQL searchSynclyEmails."""
    account_ids = [value.strip() for value in (request.account_ids or []) if isinstance(value, str) and value.strip()]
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

        filter_groups: list[dict[str, object]] = []
        if sender_emails:
            filter_groups.append({"senderEmails": sender_emails})
        if recipient_emails:
            filter_groups.append({"recipientEmails": recipient_emails})
        if account_ids and filter_groups:
            # Empty group = account-scoped query with no email filters (OR branch)
            filter_groups.append({})

        bearer = credentials.credentials if credentials else None

        async def _run_query(extra: dict[str, object]) -> list[dict[str, Any]]:
            query_input = {**base_input, **extra}
            result = await client.execute(
                "SearchSynclyEmails",
                FETCH_RELATED_EMAILS_QUERY,
                variables={"input": query_input},
                profile="default",
                bearer_token_override=bearer,
            )
            search_result = _extract_graphql_result(result, "searchSynclyEmails")
            payload = search_result.get("data") if isinstance(search_result, dict) else search_result
            return payload if isinstance(payload, list) else []

        if len(filter_groups) <= 1:
            all_items = await _run_query(filter_groups[0] if filter_groups else {})
        else:
            results_per_group = await asyncio.gather(*[_run_query(fg) for fg in filter_groups])
            all_items = [item for group in results_per_group for item in group]

        merged: dict[str, RelatedEmail] = {}
        for item in all_items:
            mapped = _map_fetch_email_row(item)
            if mapped.message_id:
                merged[mapped.message_id] = mapped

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
            "Error fetching related emails",
            data={
                "account_ids": account_ids,
                "recipient_emails": recipient_emails,
                "sender_emails": sender_emails,
            },
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to fetch related emails") from None
