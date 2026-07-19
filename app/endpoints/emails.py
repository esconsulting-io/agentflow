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
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.endpoints.attachment_access import get_authorized_attachment_metadata
from app.endpoints.shared import extract_graphql_result
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.email_graphql import SEND_EMAIL_MUTATION
from framework.email_threading import reply_threading_from_email
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.graphql_client import get_graphql_client, is_graphql_service_unavailable_error
from framework.services.s3_service import get_s3_service

logger = get_logger()
_EMAIL_QUERY_BACKEND_LIMIT = 100
_MAX_MERGED_EMAIL_QUERY_WINDOW = 500
_EMAIL_QUERY_INTEGRATION_UNAVAILABLE_DETAIL = "Syncly email query integration is unavailable."
_EMAIL_QUERY_INTEGRATION_INVALID_RESPONSE_DETAIL = "Syncly email query integration returned an invalid response."

router = APIRouter(
    prefix="/emails",
    tags=["emails"],
)


# ---------------------------------------------------------------------------
# GraphQL queries & mutations
# ---------------------------------------------------------------------------


FETCH_RELATED_EMAILS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      subject
      preview
      messageTimestamp
      direction
      from {
        email
      }
      to {
        email
      }
    }
    pagination { total offset limit }
  }
}
"""

FETCH_RELATED_EMAILS_TIMELINE_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      subject
      messageTimestamp
      direction
      from {
        email
      }
      to {
        email
      }
    }
    pagination { total offset limit }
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

FETCH_REPLY_EMAIL_METADATA_QUERY = """
query SearchReplyEmailMetadata($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      threadId
      source
      isDraft
      headers { name value }
    }
  }
}
"""


class RelatedEmailRecipient(BaseModel):
    email: str | None = None


def _require_unpadded_string(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if not value:
        raise ValueError(f"{field_name} cannot be empty")
    stripped = value.strip()
    if value != stripped:
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def _validate_optional_string_list(
    values: list[str] | None,
    field_name: str,
    *,
    case_insensitive_duplicates: bool = False,
) -> list[str] | None:
    if values is None:
        return None
    if not isinstance(values, list):
        raise ValueError(f"{field_name} must be a list")
    if not values:
        return []
    validated: list[str] = []
    seen: set[str] = set()
    for index, value in enumerate(values):
        item = _require_unpadded_string(value, f"{field_name}[{index}]")
        dedupe_key = item.lower() if case_insensitive_duplicates else item
        if dedupe_key in seen:
            raise ValueError(f"{field_name} contains duplicate value {item!r}")
        seen.add(dedupe_key)
        validated.append(item)
    return validated


def _lowercase_email_filters(values: list[str] | None) -> list[str]:
    return [value.lower() for value in values or []]


class EmailAttachmentRef(BaseModel):
    """Reference to an uploaded attachment for outbound email."""

    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(..., min_length=1, description="Attachment file_id from /attachments upload")
    name: str | None = Field(default=None, description="Override display name; defaults to attachment original_name")

    @field_validator("file_id")
    @classmethod
    def validate_file_id(cls, value: str) -> str:
        return _require_unpadded_string(value, "attachments[].file_id")

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _require_unpadded_string(value, "attachments[].name")


class _EmailMutationRequestBase(BaseModel):
    """Shared shape for ``CreateDraftRequest`` and ``SendEmailRequest``.

    The two endpoints accept identical payloads; the only behavior split is
    whether the result is persisted as a draft or sent immediately.
    """

    to: str = Field(..., min_length=1, description="Recipient email address")
    subject: str = Field(..., description="Email subject line")
    body: str = Field(..., description="Email body content (can be HTML)")
    cc: str | None = Field(None, description="CC recipients (comma-separated)")
    bcc: str | None = Field(None, description="BCC recipients (comma-separated)")
    attachments: list[EmailAttachmentRef] | None = Field(
        default=None,
        description="Attachment refs with file_id and optional name",
    )
    inReplyTo: str | None = Field(None, description="Provider-appropriate ID of the email being replied to")
    references: str | None = Field(None, description="Space-separated Message-IDs for Gmail threading")
    threadId: str | None = Field(None, description="Provider thread ID for threading")
    replyToEmailId: str | None = Field(None, description="Syncly email ID of the email being replied to")
    forwardedMessageId: str | None = Field(None, description="Provider message ID of the email to forward")

    @field_validator("to")
    @classmethod
    def validate_to(cls, value: str) -> str:
        return _require_unpadded_string(value, "to")

    @field_validator("inReplyTo", "references", "threadId", "replyToEmailId", "forwardedMessageId")
    @classmethod
    def validate_structured_optional_fields(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        return _require_unpadded_string(value, info.field_name)

    @field_validator("cc", "bcc")
    @classmethod
    def validate_optional_recipient_strings(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        if value == "":
            return None
        return _require_unpadded_string(value, info.field_name)

    @model_validator(mode="after")
    def _validate_subject_body(self):
        is_forward = self.forwardedMessageId is not None
        reply_fields = (self.replyToEmailId, self.inReplyTo, self.references, self.threadId)
        if is_forward and any(field is not None for field in reply_fields):
            raise ValueError("forwardedMessageId cannot be combined with reply threading fields")
        if self.replyToEmailId and (self.inReplyTo or self.references):
            raise ValueError("replyToEmailId cannot be combined with explicit inReplyTo or references")
        if (
            not self.replyToEmailId
            and any(field is not None for field in (self.inReplyTo, self.references, self.threadId))
            and not (self.inReplyTo and self.threadId)
        ):
            raise ValueError("Replies require both inReplyTo and threadId")
        if not is_forward:
            if not self.subject or not self.subject.strip():
                raise ValueError("Email subject is required")
            if not self.body or not self.body.strip():
                raise ValueError("Email body is required")
        return self


class CreateDraftRequest(_EmailMutationRequestBase):
    """Request to create an email draft."""


class CreateDraftResponse(BaseModel):
    """Response after creating an email draft"""

    success: bool = Field(..., description="Whether draft was created successfully")
    draft_id: str | None = Field(None, description="Gmail draft ID")
    gmail_url: str | None = Field(None, description="URL to open draft in Gmail")
    message: str = Field(..., description="Status message")


class SendEmailRequest(_EmailMutationRequestBase):
    """Request to send an email."""


class SendEmailResponse(BaseModel):
    """Response after sending an email"""

    success: bool = Field(..., description="Whether email was sent successfully")
    message_id: str | None = Field(None, description="Provider message ID (if available)")
    message: str = Field(..., description="Status message")


async def _resolve_attachments_for_graphql(
    attachments: list[EmailAttachmentRef] | None,
    current_user: AuthenticatedPrincipal,
) -> list[dict[str, str]]:
    if not attachments:
        return []

    tenant_name = current_user.tenant_name
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve_one(ref: EmailAttachmentRef) -> dict[str, str]:
        async with sem:
            try:
                metadata = await get_authorized_attachment_metadata(ref.file_id, current_user)
            except HTTPException as exc:
                if exc.status_code == 404:
                    raise HTTPException(status_code=400, detail=f"Attachment {ref.file_id} not found") from exc
                raise
            s3_key = metadata.get("s3_key")
            if not s3_key:
                raise HTTPException(status_code=400, detail=f"Attachment {ref.file_id} is missing storage key")

            s3_service = get_s3_service(tenant_name)
            content_bytes = await s3_service.download_file(s3_key, return_content=True)
            if not isinstance(content_bytes, (bytes, bytearray)):
                raise HTTPException(status_code=500, detail=f"Attachment {ref.file_id} content could not be loaded")

            declared = ref.name or ""
            name = declared or str(metadata.get("original_name") or ref.file_id)
            content_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
            content_base64 = base64.b64encode(content_bytes).decode("utf-8")
            return {"fileId": ref.file_id, "name": name, "contentType": content_type, "contentBase64": content_base64}

    results = await asyncio.gather(
        *(_resolve_one(ref) for ref in attachments),
        return_exceptions=True,
    )
    # Re-raise the first error (all coroutines have completed)
    for result in results:
        if isinstance(result, Exception):
            raise result
    return [r for r in results if not isinstance(r, BaseException)]


async def _build_email_mutation_variables(
    request: CreateDraftRequest | SendEmailRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None = None,
) -> dict[str, dict[str, Any]]:
    payload: dict[str, Any] = {
        "to": request.to,
        "subject": request.subject if request.subject else "",
        "body": request.body if request.body else "",
    }
    if request.cc is not None:
        payload["cc"] = request.cc
    if request.bcc is not None:
        payload["bcc"] = request.bcc
    resolved_attachments = await _resolve_attachments_for_graphql(request.attachments, current_user)
    if resolved_attachments:
        payload["attachments"] = resolved_attachments
    if request.replyToEmailId is not None:
        reply_email = await _fetch_reply_email_metadata(request.replyToEmailId, credentials)
        resolved_thread_id = _require_reply_thread_id(reply_email)
        if request.threadId is not None and request.threadId != resolved_thread_id:
            raise HTTPException(status_code=400, detail="replyToEmailId does not belong to threadId")
        try:
            in_reply_to, references = reply_threading_from_email(reply_email)
        except ValueError as exc:
            raise HTTPException(status_code=502, detail=f"{exc}; cannot preserve thread continuity.") from exc
        payload["inReplyTo"] = in_reply_to
        if references is not None:
            payload["references"] = references
        payload["threadId"] = resolved_thread_id
    else:
        if request.inReplyTo is not None:
            payload["inReplyTo"] = request.inReplyTo
        if request.references is not None:
            payload["references"] = request.references
        if request.threadId is not None:
            payload["threadId"] = request.threadId
    if request.forwardedMessageId is not None:
        payload["forwardedMessageId"] = request.forwardedMessageId
    return {"input": payload}


async def _fetch_reply_email_metadata(
    reply_to_email_id: str,
    credentials: HTTPAuthorizationCredentials | None,
) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Email service not available")

    data = await client.execute(
        "SearchReplyEmailMetadata",
        FETCH_REPLY_EMAIL_METADATA_QUERY,
        variables={"input": {"filters": {"ids": {"values": [reply_to_email_id]}}, "limit": 1}},
        profile="default",
        bearer_token_override=credentials.credentials if credentials else None,
        idempotent=True,
    )
    search_result = extract_graphql_result(data, "searchSynclyEmails")
    rows = search_result.get("data") if isinstance(search_result, dict) else None
    email = rows[0] if isinstance(rows, list) and rows else None
    if not isinstance(email, dict) or email.get("isDraft"):
        raise HTTPException(status_code=404, detail="Reply target email was not found")
    return email


def _require_reply_thread_id(email: dict[str, Any]) -> str:
    thread_id = email.get("threadId")
    try:
        return _require_unpadded_string(thread_id, "replyToEmailId.threadId")
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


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
        idempotent=False,
    )
    return extract_graphql_result(data, result_key)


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
    account_ids: list[str] | None = None
    sender_emails: list[str] | None = None
    recipient_emails: list[str] | None = None
    days: int = Field(default=60, ge=1, le=365)
    limit: int = Field(default=20, ge=1, le=_EMAIL_QUERY_BACKEND_LIMIT)
    direction: Literal["INBOUND", "OUTBOUND"] | None = None
    offset: int = Field(default=0, ge=0)

    @field_validator("account_ids", "sender_emails", "recipient_emails")
    @classmethod
    def validate_filter_lists(cls, value: list[str] | None, info) -> list[str] | None:
        return _validate_optional_string_list(
            value,
            info.field_name,
            case_insensitive_duplicates=info.field_name in {"sender_emails", "recipient_emails"},
        )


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


def _email_query_graphql_http_error(exc: ToolError) -> HTTPException:
    unavailable = is_graphql_service_unavailable_error(exc)
    detail = (
        _EMAIL_QUERY_INTEGRATION_UNAVAILABLE_DETAIL if unavailable else _EMAIL_QUERY_INTEGRATION_INVALID_RESPONSE_DETAIL
    )
    logger.warning(
        f"Syncly email query failed: error_type={exc.error_type} message={redact_text(exc.message)}",
        event="emails.query.integration_failure",
        data={
            "error_type": exc.error_type,
            "retryable": exc.is_retryable is True,
            "unavailable": unavailable,
        },
    )
    return HTTPException(status_code=503 if unavailable else 502, detail=detail)


@router.post("/draft", response_model=CreateDraftResponse)
async def create_email_draft(
    request: CreateDraftRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Create an email draft via the connected provider."""
    variables = await _build_email_mutation_variables(request, current_user, credentials)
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
    error_msg = draft_result_dict.get("message", "Unknown error") if draft_result_dict else "No response from server"
    return CreateDraftResponse(
        success=False, draft_id=None, gmail_url=None, message=f"Failed to create draft: {error_msg}"
    )


@router.post("/send", response_model=SendEmailResponse)
async def send_email(
    request: SendEmailRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Send an email immediately via the connected provider."""
    variables = await _build_email_mutation_variables(request, current_user, credentials)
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


@router.post("/query", response_model=list[RelatedEmail])
async def query_emails(
    request: EmailQueryRequest,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Fetch emails using flexible filters backed by GraphQL searchSynclyEmails."""
    account_ids = request.account_ids or []
    recipient_emails = _lowercase_email_filters(request.recipient_emails)
    sender_emails = _lowercase_email_filters(request.sender_emails)

    if not account_ids and not recipient_emails and not sender_emails:
        raise HTTPException(
            status_code=400,
            detail="At least one of account_ids, recipient_emails, or sender_emails is required",
        )

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail=_EMAIL_QUERY_INTEGRATION_UNAVAILABLE_DETAIL)

    base_input: dict[str, object] = {
        "days": request.days,
    }
    if request.direction:
        base_input["direction"] = request.direction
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

    async def _run_query(extra: dict[str, object], *, limit: int, offset: int) -> list[dict[str, Any]]:
        query_input = {**base_input, "limit": limit, "offset": offset, **extra}
        try:
            result = await client.execute(
                "SearchSynclyEmails",
                FETCH_RELATED_EMAILS_QUERY,
                variables={"input": query_input},
                profile="default",
                bearer_token_override=bearer,
                idempotent=True,
            )
        except ToolError as exc:
            raise _email_query_graphql_http_error(exc) from exc
        search_result = extract_graphql_result(result, "searchSynclyEmails")
        payload = search_result.get("data") if isinstance(search_result, dict) else search_result
        return payload if isinstance(payload, list) else []

    async def _run_query_window(extra: dict[str, object], window: int) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page_offset = 0
        while len(items) < window:
            page_limit = min(_EMAIL_QUERY_BACKEND_LIMIT, window - len(items))
            page = await _run_query(extra, limit=page_limit, offset=page_offset)
            items.extend(page)
            if len(page) < page_limit:
                break
            page_offset += page_limit
        return items

    result_offset = 0
    if len(filter_groups) <= 1:
        all_items = await _run_query(
            filter_groups[0] if filter_groups else {},
            limit=request.limit,
            offset=request.offset,
        )
    else:
        fetch_window = request.offset + request.limit
        if fetch_window > _MAX_MERGED_EMAIL_QUERY_WINDOW:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"offset + limit must be <= {_MAX_MERGED_EMAIL_QUERY_WINDOW} when combining email filter groups"
                ),
            )
        results_per_group = await asyncio.gather(*[_run_query_window(fg, fetch_window) for fg in filter_groups])
        all_items = [item for group in results_per_group for item in group]
        result_offset = request.offset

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
    return results[result_offset : result_offset + request.limit]
