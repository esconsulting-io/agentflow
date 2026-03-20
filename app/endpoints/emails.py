"""
Email Management Endpoints

This module provides REST API endpoints for email operations:
- POST /emails/draft - Create an email draft (Gmail/Outlook); may return a Gmail open URL
- POST /emails/send - Send an email (Gmail/Outlook)
- POST /emails/query - Query emails using fetchEmails filters
"""

import asyncio
import base64
import logging
import mimetypes
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.prompts import build_prompt
from framework.attachments import get_attachment_metadata
from framework.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.services.s3_service import get_s3_service
from tools.graphql.client_singleton import get_graphql_client


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/emails",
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
        "subject": request.subject.strip(),
        "body": request.body.strip(),
    }
    if request.cc and request.cc.strip():
        payload["cc"] = request.cc.strip()
    if request.bcc and request.bcc.strip():
        payload["bcc"] = request.bcc.strip()
    resolved_attachments = await _resolve_attachments_for_graphql(request.attachments, tenant_name)
    if resolved_attachments:
        payload["attachments"] = resolved_attachments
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
            payload = _extract_graphql_result(result, "fetchEmails")
            if not isinstance(payload, list):
                return

            for item in payload:
                mapped = _map_fetch_email_row(item)
                if mapped.message_id:
                    merged[mapped.message_id] = mapped

        # Build all scoped inputs, then execute concurrently (bounded)
        scoped_inputs: list[dict[str, object]] = []

        if account_ids:
            scoped_inputs.append(dict(base_input))

        for recipient_email in recipient_emails:
            scoped_inputs.append({**base_input, "recipientEmail": recipient_email})

        for sender_email in sender_emails:
            scoped_inputs.append({**base_input, "senderEmail": sender_email})

        query_sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

        async def _bounded_execute(inp: dict[str, object]) -> None:
            async with query_sem:
                await execute_and_merge(inp)

        # Results merge into `merged` dict; last-write-wins dedup on message_id.
        # execute_and_merge is sync on dict writes so concurrent access is safe.
        query_results = await asyncio.gather(
            *(_bounded_execute(inp) for inp in scoped_inputs),
            return_exceptions=True,
        )
        for qr in query_results:
            if isinstance(qr, Exception):
                raise qr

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

_DRAFT_REPLY_ROLE = """You are an email drafting assistant. Your sole task is to write email body text \
on behalf of the sender. You have access to tools for looking up contact, account, and email history — \
use them if you need more context to write an appropriate email.

<rules>
- Output ONLY the email body text — no subject line, no preamble like "Here is your draft", no signature block.
- Match the tone and formality of prior correspondence when available.
- Be concise and professional. Avoid filler.
- If recipient context is provided, use it to personalize the email (reference shared history, meetings, etc.) when natural.
- Do NOT emit XML tags, artifacts, tables, or UI elements. Plain email text only.
- If you call tools, synthesize the results into the email — do not dump raw data.
- When referencing times or availability, always include AM/PM and timezone (e.g. "Tuesday 10:00 AM–12:00 PM ET").
</rules>"""

_draft_reply_prompt_result = build_prompt(
    blocks=["role", "tool_guidance", "error_handling"],
    agent_name="EmailsAgent",
    block_overrides={"role": {"content": _DRAFT_REPLY_ROLE}},
)
DRAFT_REPLY_SYSTEM_PROMPT = _draft_reply_prompt_result.prompt

DRAFT_REPLY_ALLOWED_TOOLS = [
    "emails",
    "email_threads",
    "get_email",
    "search_records",
    "get_contact_information",
    "get_account_information",
    "search_meetings",
    "get_transcript",
    "get_meeting_note",
    "check_availability",
]


class ThreadEmail(BaseModel):
    email_id: str | None = None
    subject: str | None = None
    from_address: str | None = Field(None, alias="from")
    to_address: str | None = Field(None, alias="to")
    cc: str | None = None
    body: str | None = None
    preview: str | None = None
    direction: str | None = None
    message_timestamp: str | None = None

    model_config = {"populate_by_name": True}


class DraftReplyRequest(BaseModel):
    thread_emails: list[ThreadEmail]
    reply_to_email_id: str | None = None
    instructions: str | None = None
    recipient_email: str | None = None
    sender_name: str | None = None
    sender_email: str | None = None


class DraftReplyResponse(BaseModel):
    success: bool
    body: str | None = None
    message: str


async def _gather_recipient_context(
    recipient_email: str | None,
    credentials: HTTPAuthorizationCredentials | None,
) -> str:
    if not recipient_email:
        return ""

    from tools.records.records_tools import (
        CONTACT_INFORMATION_QUERY,
        SEARCH_SYNCLY_CONTACTS_QUERY,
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
        if not contact_id:
            return f"<recipient_context>\nRecipient: {recipient_email} (no contact record found)\n</recipient_context>"

        info_result = await client.execute(
            "ContactInformation",
            CONTACT_INFORMATION_QUERY,
            variables={"contactId": contact_id},
            profile="default",
            bearer_token_override=bearer,
        )

        info = (info_result or {}).get("contactInformation")
        if not info:
            name = f"{contact.get('firstName', '')} {contact.get('lastName', '')}".strip()
            return f"<recipient_context>\nContact: {name or recipient_email} ({recipient_email})\n</recipient_context>"

        return _format_recipient_context(info, recipient_email)
    except Exception:
        logger.warning("Failed to gather recipient context for %s", recipient_email, exc_info=True)
        return ""


def _format_recipient_context(info: dict[str, Any], recipient_email: str) -> str:
    lines: list[str] = ["<recipient_context>"]

    contact = info.get("contact") or {}
    name = contact.get("name") or f"{contact.get('first_name', '')} {contact.get('last_name', '')}".strip()
    title = contact.get("title")
    contact_line = f"Contact: {name or recipient_email} ({contact.get('email') or recipient_email})"
    if title:
        contact_line += f", {title}"
    lines.append(contact_line)

    account = info.get("account") or {}
    if account.get("name"):
        acct_line = f"Account: {account['name']}"
        if account.get("domain"):
            acct_line += f" ({account['domain']})"
        if account.get("owner_name"):
            acct_line += f", owned by {account['owner_name']}"
        lines.append(acct_line)

    engagement = info.get("engagement") or {}
    emails_eng = engagement.get("emails") or {}
    meetings_eng = engagement.get("meetings") or {}

    sent = emails_eng.get("sent_last_30d", 0)
    received = emails_eng.get("received_last_30d", 0)
    if sent or received:
        lines.append(f"Email activity (last 30 days): {sent} sent, {received} received")

    recent_emails = emails_eng.get("recent") or []
    if recent_emails:
        previews = []
        for e in recent_emails[:3]:
            subj = e.get("subject") or "(no subject)"
            direction = e.get("direction", "").lower()
            previews.append(f'"{subj}" ({direction})')
        lines.append(f"Recent emails: {', '.join(previews)}")

    meeting_count = meetings_eng.get("count_last_30d", 0)
    if meeting_count:
        lines.append(f"Meetings (last 30 days): {meeting_count}")

    for key, label in [("recent", "Last meeting"), ("upcoming", "Next meeting")]:
        meeting = meetings_eng.get(key) or meetings_eng.get(f"{key}_meeting")
        if isinstance(meeting, list):
            meeting = meeting[0] if meeting else None
        if meeting and meeting.get("title"):
            attendees = [
                a.get("name") or a.get("email")
                for a in (meeting.get("attendees") or [])
                if a and (a.get("name") or a.get("email"))
            ]
            mtg_line = f'{label}: "{meeting["title"]}" on {meeting.get("date") or "unknown date"}'
            if attendees:
                mtg_line += f" with {', '.join(attendees[:4])}"
            lines.append(mtg_line)

    lines.append("</recipient_context>")
    return "\n".join(lines)


def _build_agent_input(request: DraftReplyRequest, recipient_context: str) -> str:
    parts: list[str] = []

    sender = request.sender_name or "the user"
    sender_email = request.sender_email or ""
    if sender_email:
        parts.append(f"Draft an email on behalf of {sender} ({sender_email}).")
    else:
        parts.append(f"Draft an email on behalf of {sender}.")

    if request.recipient_email:
        parts.append(f"The primary recipient is {request.recipient_email}.")

    if recipient_context:
        parts.append("")
        parts.append(recipient_context)

    sorted_emails = sorted(
        request.thread_emails,
        key=lambda e: e.message_timestamp or "",
    ) if request.thread_emails else []

    if sorted_emails:
        thread_lines: list[str] = []
        for email in sorted_emails:
            thread_lines.append(
                f"From: {email.from_address or 'Unknown'}\n"
                f"To: {email.to_address or 'Unknown'}\n"
                f"Date: {email.message_timestamp or ''}\n"
                f"Subject: {email.subject or '(no subject)'}\n\n"
                f"{email.body or email.preview or '(no content)'}"
            )
        parts.append("")
        parts.append("<email_thread>")
        parts.append("\n---\n".join(thread_lines))
        parts.append("</email_thread>")

    parts.append("")
    parts.append("<instructions>")
    if sorted_emails:
        reply_target = ""
        if request.reply_to_email_id:
            target = next((e for e in sorted_emails if e.email_id == request.reply_to_email_id), None)
            if target:
                reply_target = (
                    f" Reply specifically to the email from {target.from_address or 'Unknown'}"
                    f' with subject "{target.subject or "(no subject)"}".'
                )
        parts.append(
            "Reply to the most recent email in the thread above. Match the tone and "
            f"formality of the conversation.{reply_target}"
        )
    else:
        parts.append("Compose a new email based on the context above.")
    parts.append(
        'Output ONLY the email body — no subject line, no preamble like "Here is '
        'your draft", no signature block.'
    )
    if request.instructions:
        parts.append(f"Additional instructions: {request.instructions}")
    parts.append("</instructions>")

    return "\n".join(parts)


def _text_to_html_paragraphs(text: str) -> str:
    from html import escape

    return "".join(
        f"<p>{escape(line)}</p>" if line.strip() else "<p><br></p>"
        for line in text.strip().splitlines()
    )


@router.post("/draft-reply", response_model=DraftReplyResponse)
async def draft_reply_with_ai(
    request: DraftReplyRequest,
    user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> DraftReplyResponse:
    from app.endpoints.request_context import set_request_tool_context
    from app.endpoints.shared import get_agent_registry
    from framework.models.executable import EventType

    set_request_tool_context(current_user=user, credentials=credentials)

    recipient_context = await _gather_recipient_context(request.recipient_email, credentials)
    agent_input = _build_agent_input(request, recipient_context)

    try:
        registry = get_agent_registry()
        agent = await registry.get_agent_by_name("MainAgent")
        if not agent:
            raise HTTPException(status_code=503, detail="MainAgent not available")

        collected_text: list[str] = []
        async for event in agent.run(
            input=agent_input,
            conversation_id=None,
            stream=True,
            verbose=False,
            selected_tools=DRAFT_REPLY_ALLOWED_TOOLS,
            max_turns=3,
            enable_reflection=False,
            enable_planning=False,
            request_context={
                "system_prompt_override": DRAFT_REPLY_SYSTEM_PROMPT,
                "user_name": request.sender_name or user.name,
                "user_email": request.sender_email or user.email,
            },
        ):
            if event.type == EventType.DELTA and isinstance(event.content, str):
                collected_text.append(event.content)
            elif event.type == EventType.ERROR:
                logger.error("Agent error during draft: %s", event.content)
                raise HTTPException(status_code=500, detail="Failed to generate draft reply")

        draft_body = "".join(collected_text).strip()
        if not draft_body:
            raise HTTPException(status_code=500, detail="Agent produced empty draft")

        return DraftReplyResponse(
            success=True,
            body=_text_to_html_paragraphs(draft_body),
            message="Draft generated successfully.",
        )
    except HTTPException:
        raise
    except Exception:
        logger.error("Failed to generate draft reply", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate draft reply") from None
