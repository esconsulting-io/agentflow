# pyright: reportArgumentType=false
"""
Email Management Endpoints

This module provides REST API endpoints for email operations:
- POST /emails/draft - Create an email draft (Gmail/Outlook); may return a Gmail open URL
- POST /emails/send - Send an email (Gmail/Outlook)
- POST /emails/query - Query emails using searchSynclyEmails filters
"""

import asyncio
import base64
import hashlib
import html as html_mod
import logging
import mimetypes
from pathlib import Path
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from config.settings import DEFAULT_CONCURRENCY_LIMIT, MAIN_AGENT_NAME
from framework.attachments import get_attachment_metadata
from framework.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.prompts import build_prompt
from framework.services.graphql_client import get_graphql_client
from framework.services.s3_service import get_s3_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/emails",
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


def normalize_ids(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [value.strip() for value in values if isinstance(value, str) and value.strip()]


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
    tenant_name: str,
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
    s3_service = get_s3_service(tenant_name)
    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _resolve_one(file_id: str, declared_name: str) -> dict[str, str]:
        async with sem:
            metadata = await get_attachment_metadata(file_id, tenant=tenant_name)
            if not metadata:
                raise HTTPException(status_code=400, detail=f"Attachment {file_id} not found")
            s3_key = metadata.get("s3_key")
            if not s3_key:
                raise HTTPException(status_code=400, detail=f"Attachment {file_id} is missing storage key")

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
    tenant_name: str,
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
    resolved_attachments = await _resolve_attachments_for_graphql(request.attachments, tenant_name)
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
        variables = await _build_email_mutation_variables(request, current_user.tenant_name)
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
            "Error creating draft for recipient=%s subject=%s",
            request.to,
            request.subject,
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
        variables = await _build_email_mutation_variables(request, current_user.tenant_name)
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
            "Error sending email to recipient=%s subject=%s",
            request.to,
            request.subject,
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
            "Error fetching related emails account_ids=%s recipient_emails=%s sender_emails=%s",
            account_ids,
            recipient_emails,
            sender_emails,
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to fetch related emails") from None


# ---------------------------------------------------------------------------
# Draft Reply with AI
# ---------------------------------------------------------------------------

_DRAFT_REPLY_ROLE = """You draft email replies on behalf of the sender.

<pre_compiled_context>
Context about the recipient, their account, thread participants, and the full email thread has been \
pre-gathered and included below. Use it directly — do not re-fetch this data with tools. Only call \
tools when you need information beyond what is already provided (e.g., knowledge base lookups, \
calendar availability, transcript details).
</pre_compiled_context>

<voice>
Write like a sharp CSM replying between meetings — direct, warm, natural, and specific. The reader should \
feel like a real person wrote intentionally, not that a system generated it.

Guiding principles:
- Lead with the point. First sentence answers the question, confirms the action, or states the purpose.
- Be specific over polite. "I'll send the SSO doc by Thursday" beats \
"I wanted to follow up regarding the documentation we discussed."
- Use short sentences. Vary length naturally — some fragments are fine.
- One idea per paragraph. White space is your friend.
- Use the recipient's first name once at most (at the opener). Don't repeat it.
- Reference real, concrete details from the thread or context — a meeting date, \
a ticket number, a specific feature. This is what makes an email feel personal.
- When you don't know something, say so plainly: "I need to check on that — I'll get back to you by EOD."
- End with a clear next step or ask. No "please don't hesitate to reach out" closers.
</voice>

<output_rules>
- Output ONLY the email body text — no subject line, no preamble like \
"Here is your draft", no formal signature block (no title/company/phone lines).
- End with a natural sign-off and the sender's first name. Mirror the \
sender's sign-off style from earlier emails in the thread when available — \
if they typically close with "Thanks," use that; if "Best," use that. \
When no prior sign-off is visible, use a contextually appropriate closer \
(e.g., "Thanks,", "Best,", "Cheers,") followed by the sender's first name.
- Read the thread carefully and match its register. If they write casually, \
you write casually. If they're formal, stay formal. Don't default to corporate.
- If recipient context mentions shared history (recent meetings, open deals, \
support tickets), weave in a specific reference when it's relevant — not forced.
- Do NOT emit XML tags, artifacts, tables, or UI elements. Plain email text only.
- If you call tools, synthesize the results into the email — never dump raw data.
</output_rules>

"""

# Load the email reply drafting skill at module init — single source of truth for
# tool workflows, hallucination rules, and quality checks.
_SKILL_PATH = Path(__file__).resolve().parents[2] / "skills" / "email-reply-drafting" / "SKILL.md"
_DRAFT_REPLY_SKILL_CONTENT = ""
if _SKILL_PATH.is_file():
    _raw = _SKILL_PATH.read_text(encoding="utf-8")
    # Strip YAML frontmatter
    if _raw.startswith("---"):
        _end = _raw.find("---", 3)
        if _end != -1:
            _raw = _raw[_end + 3 :]
    _DRAFT_REPLY_SKILL_CONTENT = _raw.strip()

_DRAFT_REPLY_ROLE_FULL = _DRAFT_REPLY_ROLE
if _DRAFT_REPLY_SKILL_CONTENT:
    _DRAFT_REPLY_ROLE_FULL += "\n\n" + _DRAFT_REPLY_SKILL_CONTENT

_draft_reply_prompt_result = build_prompt(
    blocks=["role", "tool_guidance", "error_handling"],
    agent_name="EmailsAgent",
    block_overrides={"role": {"content": _DRAFT_REPLY_ROLE_FULL}},
)
DRAFT_REPLY_SYSTEM_PROMPT = _draft_reply_prompt_result.prompt

DRAFT_REPLY_ALLOWED_TOOLS = [
    "emails",
    "email_threads",
    "get_email",
    "get_thread_participants",
    "search_records",
    "get_contact_information",
    "get_account_information",
    "get_opportunity_information",
    "search_meetings",
    "get_transcript",
    "get_transcript_summary",
    "get_meeting_note",
    "check_availability",
    "retrieval",
]


class DraftReplyRequest(BaseModel):
    thread_id: str | None = None
    reply_to_email_id: str | None = None
    instructions: str | None = None
    recipient_email: str | None = None
    sender_name: str | None = None
    sender_email: str | None = None

    def validate_has_thread_reference(self) -> None:
        if not self.thread_id and not self.reply_to_email_id:
            raise HTTPException(
                status_code=400,
                detail="At least one of thread_id or reply_to_email_id is required for a reply draft.",
            )


class DraftReplyResponse(BaseModel):
    success: bool
    body: str | None = None
    message: str


SEARCH_THREAD_EMAILS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId subject direction messageTimestamp threadId bodyS3Key preview isDraft
      from { email }
      to { email }
      cc { email }
    }
  }
}
"""

GET_EMAIL_BODY_QUERY = """
query GetEmailBody($bodyS3Key: String!) {
  getEmailBody(bodyS3Key: $bodyS3Key)
}
"""


async def _fetch_thread_emails(
    thread_id: str | None,
    reply_to_email_id: str | None,
    credentials: HTTPAuthorizationCredentials | None,
) -> list[dict[str, Any]]:
    """Fetch all emails in a thread with full bodies from the backend."""
    if not thread_id and not reply_to_email_id:
        return []

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Email service not available")

    bearer = credentials.credentials if credentials else None

    resolved_thread_id = thread_id
    if not resolved_thread_id and reply_to_email_id:
        result = await client.execute(
            "SearchSynclyEmails",
            SEARCH_THREAD_EMAILS_QUERY,
            variables={"input": {"filters": {"ids": {"values": [reply_to_email_id]}}, "limit": 1}},
            profile="default",
            bearer_token_override=bearer,
        )
        search_result = _extract_graphql_result(result, "searchSynclyEmails")
        emails = (search_result or {}).get("data", [])
        if emails:
            resolved_thread_id = emails[0].get("threadId")

    if not resolved_thread_id:
        return []

    result = await client.execute(
        "SearchSynclyEmails",
        SEARCH_THREAD_EMAILS_QUERY,
        variables={
            "input": {
                "filters": {"threadId": {"values": [resolved_thread_id]}},
                "limit": 50,
                "sorting": {"field": "messageTimestamp", "direction": "asc"},
            }
        },
        profile="default",
        bearer_token_override=bearer,
    )
    search_result = _extract_graphql_result(result, "searchSynclyEmails")
    emails = (search_result or {}).get("data", [])
    if not emails:
        return []

    emails = [e for e in emails if not e.get("isDraft")]

    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _load_body(email: dict[str, Any]) -> dict[str, Any]:
        s3_key = email.get("bodyS3Key")
        if not s3_key:
            return email
        async with sem:
            try:
                body_data = await client.execute(
                    "GetEmailBody",
                    GET_EMAIL_BODY_QUERY,
                    variables={"bodyS3Key": s3_key},
                    profile="default",
                    bearer_token_override=bearer,
                )
                raw = _extract_graphql_result(body_data, "getEmailBody")
                email["body"] = _strip_html(raw) if raw else None
            except (ConnectionError, TimeoutError, ValueError):
                logger.debug(f"Failed to fetch email body for {email.get('emailId')}", exc_info=True)
        return email

    return await asyncio.gather(*(_load_body(e) for e in emails))


def _flatten_address_list(recipients: list[dict[str, Any]] | None) -> str:
    if not recipients:
        return ""
    return ", ".join(r.get("email", "") for r in recipients if r.get("email"))


def _first_email_address(recipients: list[dict[str, Any]] | None) -> str | None:
    """Extract the first email address from a recipient list. Used for single-recipient resolution."""
    if not recipients:
        return None
    for r in recipients:
        addr = r.get("email", "").strip()
        if addr:
            return addr
    return None


def _strip_html(html: str, max_length: int = 0) -> str:
    """Convert HTML email body to plain text for prompt inclusion."""
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    text = re.sub(r"</p>\s*<p[^>]*>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_mod.unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if max_length and len(text) > max_length:
        text = text[:max_length] + "..."
    return text


MAX_RECENT_FULL_BODY_EMAILS = 8
MAX_OLDER_EMAIL_PREVIEW_CHARS = 300


async def _gather_recipient_context(
    recipient_email: str | None,
    credentials: HTTPAuthorizationCredentials | None,
) -> str:
    if not recipient_email:
        return ""

    from tools.records.records_tools import (
        GET_ACCOUNT_QUERY,
        GET_CONTACT_QUERY,
        SEARCH_SYNCLY_CONTACTS_QUERY,
        SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
    )

    client = await get_graphql_client()
    if client is None:
        return ""

    bearer = credentials.credentials if credentials else None

    try:
        search_result = await client.execute(
            "SearchSynclyContacts",
            SEARCH_SYNCLY_CONTACTS_QUERY,
            variables={"input": {"query": recipient_email, "limit": 1}},
            profile="default",
            bearer_token_override=bearer,
        )

        contacts = (search_result or {}).get("searchSynclyContacts", {}).get("data", [])
        if not contacts:
            return f"<recipient_context>\nRecipient: {recipient_email} (no contact record found)\n</recipient_context>"

        contact = contacts[0]
        contact_id = contact.get("contactId")
        account_id = contact.get("accountId")
        if not contact_id:
            return f"<recipient_context>\nRecipient: {recipient_email} (no contact record found)\n</recipient_context>"

        async def _fetch_contact() -> dict[str, Any] | None:
            try:
                result = await client.execute(
                    "GetSynclyContact",
                    GET_CONTACT_QUERY,
                    variables={"contactId": contact_id},
                    profile="default",
                    bearer_token_override=bearer,
                )
                return (result or {}).get("synclyContact")
            except (ConnectionError, TimeoutError, ValueError):
                logger.debug(f"Failed to fetch contact for {contact_id}", exc_info=True)
                return None

        async def _fetch_account() -> dict[str, Any] | None:
            if not account_id:
                return None
            try:
                result = await client.execute(
                    "GetSynclyAccount",
                    GET_ACCOUNT_QUERY,
                    variables={"accountId": account_id},
                    profile="default",
                    bearer_token_override=bearer,
                )
                return (result or {}).get("synclyAccount")
            except (ConnectionError, TimeoutError, ValueError):
                logger.debug(f"Failed to fetch account for {account_id}", exc_info=True)
                return None

        async def _fetch_open_opps() -> list[dict[str, Any]]:
            if not account_id:
                return []
            try:
                result = await client.execute(
                    "SearchSynclyOpportunities",
                    SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
                    variables={
                        "input": {
                            "filters": {
                                "bool": {
                                    "must": [
                                        {"term": {"accountId": account_id}},
                                        {"term": {"isClosed": False}},
                                    ]
                                }
                            },
                            "limit": 5,
                        }
                    },
                    profile="default",
                    bearer_token_override=bearer,
                )
                return ((result or {}).get("searchSynclyOpportunities") or {}).get("data") or []
            except (ConnectionError, TimeoutError, ValueError):
                logger.debug(f"Failed to fetch opportunities for account {account_id}", exc_info=True)
                return []

        async def _fetch_other_contacts() -> list[dict[str, Any]]:
            if not account_id:
                return []
            try:
                result = await client.execute(
                    "SearchSynclyContacts",
                    SEARCH_SYNCLY_CONTACTS_QUERY,
                    variables={
                        "input": {
                            "filters": {"bool": {"must": [{"term": {"accountId": account_id}}]}},
                            "limit": 10,
                        }
                    },
                    profile="default",
                    bearer_token_override=bearer,
                )
                return ((result or {}).get("searchSynclyContacts") or {}).get("data") or []
            except (ConnectionError, TimeoutError, ValueError):
                logger.debug(f"Failed to fetch contacts for account {account_id}", exc_info=True)
                return []

        contact_detail, account_detail, open_opps, other_contacts = await asyncio.gather(
            _fetch_contact(),
            _fetch_account(),
            _fetch_open_opps(),
            _fetch_other_contacts(),
        )

        if not contact_detail:
            name = f"{contact.get('firstName', '')} {contact.get('lastName', '')}".strip()
            return f"<recipient_context>\nContact: {name or recipient_email} ({recipient_email})\n</recipient_context>"

        return _format_recipient_context(contact_detail, account_detail, open_opps, other_contacts, recipient_email)
    except (ConnectionError, TimeoutError, ValueError):
        # Hash the recipient to preserve PII while still correlating retries.
        _recipient_hash = hashlib.sha256(recipient_email.encode()).hexdigest()[:10]
        logger.warning(
            f"Failed to gather recipient context for recipient_hash={_recipient_hash}",
            exc_info=True,
        )
        return ""


def _format_contact_name(c: dict[str, Any]) -> str:
    name = f"{c.get('firstName', '')} {c.get('lastName', '')}".strip()
    title = c.get("title")
    return f"{name} ({title})" if title else name


def _format_recipient_context(
    contact: dict[str, Any],
    account: dict[str, Any] | None,
    open_opps: list[dict[str, Any]],
    other_contacts: list[dict[str, Any]],
    recipient_email: str,
) -> str:
    lines: list[str] = ["<recipient_context>"]

    name = f"{contact.get('firstName', '')} {contact.get('lastName', '')}".strip()
    title = contact.get("title")
    contact_line = f"Contact: {name or recipient_email} ({contact.get('email') or recipient_email})"
    if title:
        contact_line += f", {title}"
    lines.append(contact_line)

    if account and account.get("name"):
        acct_line = f"Account: {account['name']}"
        if account.get("domain"):
            acct_line += f" ({account['domain']})"
        lines.append(acct_line)

        sr = account.get("sourceRecord") or {}
        if isinstance(sr, str):
            import json as _json

            try:
                sr = _json.loads(sr)
            except (ValueError, TypeError):
                sr = {}

        health = sr.get("health_flag") or sr.get("Health_Flag__c")
        if health:
            lines.append(f"Account health: {health}")

        renewal = sr.get("renewal_date") or sr.get("Renewal_Date__c")
        if renewal:
            lines.append(f"Renewal date: {renewal}")

        revenue = sr.get("revenue") or sr.get("AnnualRevenue")
        if revenue is not None:
            try:
                lines.append(f"Revenue: ${float(revenue):,.0f}")
            except (ValueError, TypeError):
                lines.append(f"Revenue: {revenue}")

    if open_opps:
        lines.append("Open opportunities:")
        for opp in open_opps[:3]:
            opp_line = f"  - {opp.get('name', 'Unnamed')}"
            if opp.get("stageName"):
                opp_line += f" ({opp['stageName']})"
            amount = opp.get("amount")
            if amount is not None:
                try:
                    opp_line += f" — ${float(amount):,.0f}"
                except (ValueError, TypeError):
                    opp_line += f" — {amount}"
            if opp.get("closeDate"):
                opp_line += f", close {opp['closeDate']}"
            lines.append(opp_line)

    filtered_contacts = [c for c in other_contacts if c.get("email") and c["email"].lower() != recipient_email.lower()]
    if filtered_contacts:
        names = [_format_contact_name(c) for c in filtered_contacts[:5]]
        lines.append(f"Other key contacts: {', '.join(names)}")

    lines.append("</recipient_context>")
    return "\n".join(lines)


def _build_agent_input(
    request: DraftReplyRequest,
    thread_emails: list[dict[str, Any]],
    recipient_context: str,
    participant_context: str = "",
    recipient_email: str | None = None,
) -> str:
    parts: list[str] = []

    sender = request.sender_name or "the user"
    sender_email = request.sender_email or ""
    if sender_email:
        parts.append(f"Draft an email reply on behalf of {sender} ({sender_email}).")
    else:
        parts.append(f"Draft an email reply on behalf of {sender}.")

    if recipient_email:
        parts.append(f"The primary recipient is {recipient_email}.")

    if recipient_context:
        parts.append("")
        parts.append(recipient_context)

    if participant_context:
        parts.append("")
        parts.append(participant_context)

    if thread_emails:
        total = len(thread_emails)
        thread_lines: list[str] = []
        for i, email in enumerate(thread_emails):
            from_addr = _flatten_address_list(email.get("from")) or "Unknown"
            to_addr = _flatten_address_list(email.get("to")) or "Unknown"
            is_recent = i >= total - MAX_RECENT_FULL_BODY_EMAILS
            body = email.get("body") or email.get("preview") or ""
            if not is_recent and body:
                body = body[:MAX_OLDER_EMAIL_PREVIEW_CHARS] + (
                    "..." if len(body) > MAX_OLDER_EMAIL_PREVIEW_CHARS else ""
                )
            thread_lines.append(
                f"From: {from_addr}\n"
                f"To: {to_addr}\n"
                f"Date: {email.get('messageTimestamp', '')}\n"
                f"Subject: {email.get('subject') or '(no subject)'}\n\n"
                f"{body or '(no content)'}"
            )
        parts.append("")
        parts.append("<email_thread>")
        parts.append("\n---\n".join(thread_lines))
        parts.append("</email_thread>")

    parts.append("")
    parts.append("<instructions>")
    if thread_emails:
        reply_target = ""
        if request.reply_to_email_id:
            target = next(
                (e for e in thread_emails if e.get("emailId") == request.reply_to_email_id),
                None,
            )
            if target:
                target_from = _flatten_address_list(target.get("from")) or "Unknown"
                reply_target = (
                    f" Reply specifically to the email from {target_from}"
                    f' with subject "{target.get("subject") or "(no subject)"}".'
                )
        parts.append(
            "Reply to the most recent email in the thread above. Match the tone and "
            f"formality of the conversation.{reply_target}"
        )
    else:
        parts.append("Draft an appropriate email reply based on the available context.")
    parts.append(
        'Output ONLY the email body — no subject line, no preamble like "Here is '
        'your draft", no formal signature block. End with a natural sign-off '
        "and the sender's first name. Subject and recipients are handled by the UI."
    )
    if request.instructions:
        parts.append(f"Additional instructions: {request.instructions}")
    parts.append("</instructions>")

    return "\n".join(parts)


async def _gather_thread_participants_context(
    thread_id: str | None,
    sender_email: str | None,
    primary_recipient_email: str | None,
) -> str:
    """Format thread participants as a prompt context block using the shared tool function."""
    if not thread_id:
        return ""

    try:
        from tools.emails.emails_tools import _resolve_thread_participants

        participants = await _resolve_thread_participants(
            thread_id,
            sender_email,
            primary_recipient_email,
        )
    except (ConnectionError, TimeoutError, ValueError, ImportError):
        logger.debug("Failed to gather thread participants", exc_info=True)
        return ""

    if not participants:
        return ""

    lines = ["<thread_participants>"]
    for p in participants:
        name = p.get("name", p.get("email", ""))
        email = p.get("email", "")
        title = p.get("title")
        line = f"- {name} ({email})" if name != email else f"- {email}"
        if title:
            line += f", {title}"
        lines.append(line)
    lines.append("</thread_participants>")
    return "\n".join(lines)


def _text_to_html_paragraphs(text: str) -> str:
    """Convert plain text to HTML paragraphs suitable for email.

    Consecutive non-blank lines are joined with <br> inside a single <p>.
    Blank lines create paragraph breaks (<p> boundaries).
    """
    from html import escape

    paragraphs: list[str] = []
    current_lines: list[str] = []
    for line in text.strip().splitlines():
        if line.strip():
            current_lines.append(escape(line))
        else:
            if current_lines:
                paragraphs.append(f"<p>{'<br>'.join(current_lines)}</p>")
                current_lines = []
    if current_lines:
        paragraphs.append(f"<p>{'<br>'.join(current_lines)}</p>")
    return "".join(paragraphs) if paragraphs else ""


async def _build_draft_request_context(
    *,
    user: Any,
    user_settings: dict[str, Any],
    user_profile: dict[str, Any],
    system_prompt: str,
    sender_name: str | None = None,
    sender_email: str | None = None,
) -> dict[str, Any]:
    """Build the request_context dict shared by all draft endpoints.

    KB / skill / artifact catalog blocks are NOT injected here — the agent
    builds them itself via the registered ``available_<r>s`` prompt blocks
    once ``agent.run()`` binds its agent_id contextvar.
    """
    request_context: dict[str, Any] = {
        "system_prompt_override": system_prompt,
        "user_name": sender_name or user.name,
        "user_email": sender_email or user.email,
        "user_company": getattr(user, "tenant_name", None),
    }

    if user_profile.get("title"):
        request_context["user_title"] = user_profile["title"]
    if user_profile.get("department"):
        request_context["user_department"] = user_profile["department"]
    if user_profile.get("is_manager"):
        request_context["user_is_manager"] = True

    personalization = user_settings.get("personalization")
    if isinstance(personalization, dict):
        request_context["personalization"] = {
            "baseStyleTone": personalization.get("baseStyleTone", "default"),
            "customInstructions": personalization.get("customInstructions", ""),
            "aboutUser": personalization.get("aboutUser", ""),
        }

    return request_context


async def _run_draft_agent(
    agent_input: str,
    request_context: dict[str, Any],
    allowed_tools: list[str],
    max_turns: int = 5,
) -> str:
    """Run MainAgent for drafting, collect text output. Raises HTTPException on failure."""
    from app.endpoints.shared import get_agent_registry
    from framework.models.executable import EventType

    registry = get_agent_registry()
    agent = await registry.get_agent_by_name(MAIN_AGENT_NAME)
    if not agent:
        raise HTTPException(status_code=503, detail="MainAgent not available")

    collected_text: list[str] = []
    async for event in agent.run(
        input=agent_input,
        conversation_id=None,
        stream=True,
        verbose=False,
        selected_tools=allowed_tools,
        max_turns=max_turns,
        enable_reflection=False,
        enable_planning=False,
        request_context=request_context,
    ):
        if event.type == EventType.DELTA and isinstance(event.content, str):
            collected_text.append(event.content)
        elif event.type == EventType.ERROR:
            logger.error(f"Agent error during draft: {event.content}")
            raise HTTPException(status_code=500, detail="Failed to generate draft")

    draft_text = "".join(collected_text).strip()
    if not draft_text:
        raise HTTPException(status_code=500, detail="Agent produced empty draft")

    return draft_text


async def _load_user_context(user: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load user settings (personalization) and profile (title, department) in parallel."""
    from framework.services.settings_service import get_settings_service

    async def _load_settings() -> dict[str, Any]:
        try:
            svc = await get_settings_service()
            settings = await svc.get_settings(user_id=user.auth0_user_id)
            return settings if isinstance(settings, dict) else {}
        except (RuntimeError, OSError):
            logger.debug("Failed to load user settings for draft-reply", exc_info=True)
            return {}

    async def _load_profile() -> dict[str, Any]:
        try:
            from framework.context.tool_context import get_bearer_token

            client = await get_graphql_client()
            if client is None:
                return {}
            bearer = get_bearer_token()
            data = await client.execute(
                "MeProfile",
                "query MeProfile { me { title department managedReps { userId } } }",
                bearer_token_override=bearer,
            )
            me = (data or {}).get("me") if isinstance(data, dict) else None
            if not isinstance(me, dict):
                return {}
            profile: dict[str, Any] = {}
            for key in ("title", "department"):
                val = me.get(key)
                if isinstance(val, str) and val.strip():
                    profile[key] = val.strip()
            managed_reps = me.get("managedReps")
            if isinstance(managed_reps, list) and len(managed_reps) > 0:
                profile["is_manager"] = True
            return profile
        except (ConnectionError, TimeoutError, ValueError):
            logger.debug("Failed to load user profile for draft-reply", exc_info=True)
            return {}

    settings, profile = await asyncio.gather(_load_settings(), _load_profile())
    return settings, profile


@router.post("/draft-reply", response_model=DraftReplyResponse)
async def draft_reply_with_ai(
    request: DraftReplyRequest,
    user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> DraftReplyResponse:
    from app.endpoints.request_context import set_request_tool_context

    set_request_tool_context(current_user=user, credentials=credentials)
    request.validate_has_thread_reference()

    thread_emails, (user_settings, user_profile) = await asyncio.gather(
        _fetch_thread_emails(request.thread_id, request.reply_to_email_id, credentials),
        _load_user_context(user),
    )

    recipient_email = request.recipient_email
    if not recipient_email and request.reply_to_email_id and thread_emails:
        target = next(
            (e for e in thread_emails if e.get("emailId") == request.reply_to_email_id),
            None,
        )
        if target:
            direction = (target.get("direction") or "").upper()
            if direction == "OUTBOUND":
                recipient_email = _first_email_address(target.get("to"))
            else:
                recipient_email = _first_email_address(target.get("from"))

    resolved_thread_id = request.thread_id
    if not resolved_thread_id and thread_emails:
        resolved_thread_id = thread_emails[0].get("threadId")

    recipient_context, participant_context = await asyncio.gather(
        _gather_recipient_context(recipient_email, credentials),
        _gather_thread_participants_context(resolved_thread_id, request.sender_email, recipient_email),
    )

    agent_input = _build_agent_input(
        request,
        thread_emails,
        recipient_context,
        participant_context,
        recipient_email=recipient_email,
    )

    request_context = await _build_draft_request_context(
        user=user,
        user_settings=user_settings,
        user_profile=user_profile,
        system_prompt=DRAFT_REPLY_SYSTEM_PROMPT,
        sender_name=request.sender_name,
        sender_email=request.sender_email,
    )

    try:
        draft_text = await _run_draft_agent(agent_input, request_context, DRAFT_REPLY_ALLOWED_TOOLS)
        return DraftReplyResponse(
            success=True,
            body=_text_to_html_paragraphs(draft_text),
            message="Draft generated successfully.",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to generate draft reply", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate draft reply") from None


# ---------------------------------------------------------------------------
# Draft Email (New Composition)
# ---------------------------------------------------------------------------

_DRAFT_EMAIL_ROLE = """You compose new emails on behalf of the sender.

<pre_compiled_context>
If context about the recipient or their account is provided below, use it directly — do not \
re-fetch with tools. Call tools only for information beyond what is provided.
</pre_compiled_context>

<voice>
Write like a sharp CSM composing a purposeful email — direct, warm, and specific. The reader \
should feel like a real person wrote this intentionally.

Guiding principles:
- Lead with the purpose. First sentence states why you're writing.
- Be specific over polite. Reference concrete details (a meeting, a feature, a date).
- Use short sentences. Vary length naturally.
- One idea per paragraph.
- Use the recipient's first name once at most.
- End with a clear next step or ask.
</voice>

<output_rules>
Output valid JSON with exactly these keys:
- "subject": a clear, factual subject line specific to the email's purpose. Not clickbait.
- "body": the email body text. No formal signature block — but end with a \
natural sign-off and the sender's first name (e.g., "Best,\nJustin").
- "to": recipient email address, or null if unknown.
- "cc": CC email addresses (comma-separated), or null if none.
- "bcc": BCC email addresses (comma-separated), or null if none.

No preamble, no markdown fences, no explanation — just the JSON object.
</output_rules>

"""

_COMPOSITION_SKILL_PATH = Path(__file__).resolve().parents[2] / "skills" / "email-composition" / "SKILL.md"
_DRAFT_EMAIL_SKILL_CONTENT = ""
if _COMPOSITION_SKILL_PATH.is_file():
    _raw_comp = _COMPOSITION_SKILL_PATH.read_text(encoding="utf-8")
    if _raw_comp.startswith("---"):
        _end_comp = _raw_comp.find("---", 3)
        if _end_comp != -1:
            _raw_comp = _raw_comp[_end_comp + 3 :]
    _DRAFT_EMAIL_SKILL_CONTENT = _raw_comp.strip()

_DRAFT_EMAIL_ROLE_FULL = _DRAFT_EMAIL_ROLE
if _DRAFT_EMAIL_SKILL_CONTENT:
    _DRAFT_EMAIL_ROLE_FULL += "\n\n" + _DRAFT_EMAIL_SKILL_CONTENT

_draft_email_prompt_result = build_prompt(
    blocks=["role", "tool_guidance", "error_handling"],
    agent_name="EmailsAgent",
    block_overrides={"role": {"content": _DRAFT_EMAIL_ROLE_FULL}},
)
DRAFT_EMAIL_SYSTEM_PROMPT = _draft_email_prompt_result.prompt

DRAFT_EMAIL_ALLOWED_TOOLS = [
    "emails",
    "email_threads",
    "get_email",
    "search_records",
    "get_contact_information",
    "get_account_information",
    "get_opportunity_information",
    "search_meetings",
    "get_transcript",
    "get_transcript_summary",
    "get_meeting_note",
    "check_availability",
    "retrieval",
]


class DraftEmailRequest(BaseModel):
    instructions: str
    recipient_email: str | None = None
    sender_name: str | None = None
    sender_email: str | None = None


class DraftEmailResponse(BaseModel):
    success: bool
    subject: str | None = None
    body: str | None = None
    to: str | None = None
    cc: str | None = None
    bcc: str | None = None
    message: str


def _try_parse_structured_draft(text: str) -> dict[str, Any] | None:
    """Parse agent output as structured JSON for new emails.

    Handles: raw JSON, markdown-fenced JSON, and JSON preceded by preamble text.
    """
    import json

    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and parsed.get("body"):
            return parsed
    except (json.JSONDecodeError, ValueError):
        pass

    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        try:
            parsed = json.loads(text[first_brace : last_brace + 1])
            if isinstance(parsed, dict) and parsed.get("body"):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass

    return None


def _build_compose_agent_input(
    request: DraftEmailRequest,
    recipient_context: str,
) -> str:
    parts: list[str] = []

    sender = request.sender_name or "the user"
    sender_email = request.sender_email or ""
    if sender_email:
        parts.append(f"Compose a new email on behalf of {sender} ({sender_email}).")
    else:
        parts.append(f"Compose a new email on behalf of {sender}.")

    if request.recipient_email:
        parts.append(f"The intended recipient is {request.recipient_email}.")

    if recipient_context:
        parts.append("")
        parts.append(recipient_context)

    parts.append("")
    parts.append("<instructions>")
    parts.append(request.instructions)
    parts.append(
        "Output valid JSON with keys: subject, body, to, cc, bcc. "
        "Use null for any field you cannot determine. No preamble or markdown."
    )
    parts.append("</instructions>")

    return "\n".join(parts)


@router.post("/draft-email", response_model=DraftEmailResponse)
async def draft_email_with_ai(
    request: DraftEmailRequest,
    user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> DraftEmailResponse:
    from app.endpoints.request_context import set_request_tool_context

    set_request_tool_context(current_user=user, credentials=credentials)

    recipient_context_coro = _gather_recipient_context(request.recipient_email, credentials)
    user_context_coro = _load_user_context(user)

    recipient_context, (user_settings, user_profile) = await asyncio.gather(
        recipient_context_coro,
        user_context_coro,
    )

    agent_input = _build_compose_agent_input(request, recipient_context)

    request_context = await _build_draft_request_context(
        user=user,
        user_settings=user_settings,
        user_profile=user_profile,
        system_prompt=DRAFT_EMAIL_SYSTEM_PROMPT,
        sender_name=request.sender_name,
        sender_email=request.sender_email,
    )

    try:
        draft_text = await _run_draft_agent(agent_input, request_context, DRAFT_EMAIL_ALLOWED_TOOLS)

        parsed = _try_parse_structured_draft(draft_text)
        if parsed:
            return DraftEmailResponse(
                success=True,
                subject=parsed.get("subject"),
                body=_text_to_html_paragraphs(parsed.get("body", "")),
                to=parsed.get("to"),
                cc=parsed.get("cc"),
                bcc=parsed.get("bcc"),
                message="Draft generated successfully.",
            )

        return DraftEmailResponse(
            success=True,
            body=_text_to_html_paragraphs(draft_text),
            message="Draft generated successfully.",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to generate draft email", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate draft email") from None
