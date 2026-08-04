"""
Email AI Drafting Endpoints

This module provides REST API endpoints that use the agent framework to draft
emails on behalf of the user:
- POST /emails/draft-reply - Draft a reply to an existing thread
- POST /emails/draft-email - Compose a new email

Both routes live under the shared ``/emails`` prefix so URLs stay identical to
when the code lived in ``emails.py``.
"""

import asyncio
import hashlib
import json
import logging
from pathlib import Path
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.shared import extract_graphql_result
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from config.settings import DEFAULT_CONCURRENCY_LIMIT, MAIN_AGENT_NAME
from framework.email_threading import reply_threading_from_email
from framework.exceptions import FrameworkError, ToolError
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.personalization import extract_personalization
from framework.prompts import build_prompt
from framework.security.redaction import redact_text
from framework.services.graphql_client import get_graphql_client
from framework.utils.validation import EMAIL_RE

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/emails",
    tags=["emails"],
)

DRAFT_AGENT_SELECTED_TOOLS = [
    "EmailsAgent",
    "RecordsAgent",
    "MeetingsAgent",
    "ResearchAgent",
    "TasksAgent",
    "retrieval",
    "search_slack_messages",
    "get_slack_channel_history",
    "get_slack_thread_replies",
    "search_attachments",
    "read_file",
]


def _log_tool_error(message: str, exc: ToolError) -> None:
    logger.warning(
        (
            f"{message}: tool_name={exc.tool_name or 'unknown'} "
            f"error_type={exc.error_type} message={redact_text(exc.message)}"
        ),
        exc_info=True,
    )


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
- Do not send, save, update, delete, or manage emails from this endpoint. Draft text only.
</output_rules>

"""

# The `email-drafting` skill is the single source of truth shared with the
# in-chat agents, where it teaches the `<draft_email>` artifact emission and
# revision flow. These endpoints have a plain-text (reply) / JSON (compose)
# output contract instead, so before appending the skill to the endpoint role we
# strip the chat-only artifact sections and the opposite variant's sections:
# the reply endpoint drops the compose-only block, the compose endpoint drops the
# reply-only block. The shared sections (context gathering, tool reference, voice,
# anti-hallucination, quality checks) reach both endpoints unchanged.
_SKILLS_DIR = Path(__file__).resolve().parents[2] / "skills"
_CHAT_ONLY_RE = re.compile(r"<!-- chat-only:start -->.*?<!-- chat-only:end -->\n*", re.DOTALL)
_COMPOSE_ONLY_RE = re.compile(r"<!-- compose-only:start -->.*?<!-- compose-only:end -->\n*", re.DOTALL)
_REPLY_ONLY_RE = re.compile(r"<!-- reply-only:start -->.*?<!-- reply-only:end -->\n*", re.DOTALL)
_VARIANT_MARKER_RE = re.compile(r"<!-- (?:compose|reply)-only:(?:start|end) -->\n*")


def _load_endpoint_skill(name: str, *, variant: str) -> str:
    """Return a draft skill body for one endpoint variant.

    Strips YAML frontmatter, the chat-only artifact sections, and the opposite
    variant's block. ``variant`` must be ``"compose"`` or ``"reply"``. The
    endpoint prompts require the skill content, so a missing skill file or an
    empty stripped body fails loudly at import time.
    """
    if variant not in ("compose", "reply"):
        raise ValueError(f"unknown draft skill variant: {variant!r}")
    path = _SKILLS_DIR / name / "SKILL.md"
    raw = path.read_text(encoding="utf-8")
    if raw.startswith("---"):
        end = raw.find("---", 3)
        if end != -1:
            raw = raw[end + 3 :]
    body = _CHAT_ONLY_RE.sub("", raw)
    body = (_REPLY_ONLY_RE if variant == "compose" else _COMPOSE_ONLY_RE).sub("", body)
    body = _VARIANT_MARKER_RE.sub("", body).strip()
    if not body:
        raise RuntimeError(f"draft skill '{name}' produced an empty {variant} body")
    return body


_DRAFT_REPLY_SKILL_CONTENT = _load_endpoint_skill("email-drafting", variant="reply")

_DRAFT_REPLY_ROLE_FULL = _DRAFT_REPLY_ROLE + "\n\n" + _DRAFT_REPLY_SKILL_CONTENT

_draft_reply_prompt_result = build_prompt(
    blocks=["role", "tool_guidance", "error_handling"],
    agent_name=MAIN_AGENT_NAME,
    role="agent",
    block_overrides={"role": {"content": _DRAFT_REPLY_ROLE_FULL}},
)
DRAFT_REPLY_SYSTEM_PROMPT = _draft_reply_prompt_result.prompt

MAX_DRAFT_INSTRUCTIONS_CHARS = 6000
MAX_DRAFT_THREAD_BODY_CHARS = 8000
MAX_DRAFT_ID_CHARS = 512
MAX_DRAFT_EMAIL_CHARS = 254


def _optional_free_text(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    return text or None


def _validate_optional_id(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not value:
        raise HTTPException(status_code=400, detail=f"{field_name} cannot be blank")
    if value != value.strip():
        raise HTTPException(status_code=400, detail=f"{field_name} cannot contain surrounding whitespace")
    return value


def _validate_optional_email(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    if not value:
        raise HTTPException(status_code=400, detail=f"{field_name} cannot be blank")
    if value != value.strip():
        raise HTTPException(status_code=400, detail=f"{field_name} cannot contain surrounding whitespace")
    if not EMAIL_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail=f"{field_name} must be a valid email address")
    return value


def _json_for_prompt(value: Any) -> str:
    """Serialize untrusted context so XML-ish prompt blocks cannot be closed by email/user text."""
    return (
        json.dumps(value, ensure_ascii=True, separators=(",", ":"))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _prompt_json_block(name: str, value: Any) -> str:
    return f"<{name}_json>\n{_json_for_prompt(value)}\n</{name}_json>"


class DraftReplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thread_id: str | None = Field(default=None, max_length=MAX_DRAFT_ID_CHARS)
    reply_to_email_id: str | None = Field(default=None, max_length=MAX_DRAFT_ID_CHARS)
    instructions: str | None = Field(default=None, max_length=MAX_DRAFT_INSTRUCTIONS_CHARS)
    recipient_email: str | None = Field(default=None, max_length=MAX_DRAFT_EMAIL_CHARS)
    sender_name: str | None = Field(default=None, max_length=200)
    sender_email: str | None = Field(default=None, max_length=MAX_DRAFT_EMAIL_CHARS)

    def validate_contract(self) -> None:
        self.thread_id = _validate_optional_id(self.thread_id, field_name="thread_id")
        self.reply_to_email_id = _validate_optional_id(self.reply_to_email_id, field_name="reply_to_email_id")
        self.instructions = _optional_free_text(self.instructions)
        self.recipient_email = _validate_optional_email(self.recipient_email, field_name="recipient_email")
        self.sender_name = _optional_free_text(self.sender_name)
        self.sender_email = _validate_optional_email(self.sender_email, field_name="sender_email")

    def validate_has_thread_reference(self) -> None:
        self.validate_contract()
        if not self.thread_id and not self.reply_to_email_id:
            raise HTTPException(
                status_code=400,
                detail="At least one of thread_id or reply_to_email_id is required for a reply draft.",
            )


class DraftReplyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: bool
    body: str | None = None
    thread_id: str | None = None
    reply_to_email_id: str | None = None
    in_reply_to: str | None = None
    references: str | None = None
    message: str


SEARCH_THREAD_EMAILS_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId messageId subject direction messageTimestamp threadId bodyS3Key preview isDraft source
      headers { name value }
      from { email }
      to { email }
      cc { email }
    }
  }
}
"""

EMAIL_BODY_BY_ID_QUERY = """
query SearchEmailBodyById($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      body
    }
  }
}
"""


def _build_reply_threading_metadata(
    request: DraftReplyRequest,
    thread_emails: list[dict[str, Any]],
    resolved_thread_id: str | None,
) -> dict[str, str | None]:
    target = None
    if request.reply_to_email_id:
        target = next((email for email in thread_emails if email.get("emailId") == request.reply_to_email_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="Reply target email was not found in the requested thread")
    elif thread_emails:
        target = thread_emails[-1]

    if not target:
        return {
            "thread_id": resolved_thread_id,
            "reply_to_email_id": request.reply_to_email_id,
            "in_reply_to": None,
            "references": None,
        }

    try:
        in_reply_to, references = reply_threading_from_email(target)
    except ValueError as exc:
        raise HTTPException(status_code=502, detail=f"{exc}; cannot preserve thread continuity.") from exc
    return {
        "thread_id": resolved_thread_id or target.get("threadId"),
        "reply_to_email_id": target.get("emailId"),
        "in_reply_to": in_reply_to,
        "references": references,
    }


async def _fetch_thread_emails(
    thread_id: str | None,
    reply_to_email_id: str | None,
    credentials: HTTPAuthorizationCredentials | None,
) -> list[dict[str, Any]]:
    """Fetch thread emails, loading full bodies only for recent messages and the explicit reply target."""
    from tools.emails.emails_tools import html_to_plain_text

    thread_id = _validate_optional_id(thread_id, field_name="thread_id")
    reply_to_email_id = _validate_optional_id(reply_to_email_id, field_name="reply_to_email_id")
    if not thread_id and not reply_to_email_id:
        return []

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Email service not available")

    bearer = credentials.credentials if credentials else None

    async def _fetch_email_by_id(email_id: str) -> dict[str, Any] | None:
        result = await client.execute(
            "SearchSynclyEmails",
            SEARCH_THREAD_EMAILS_QUERY,
            variables={"input": {"filters": {"ids": {"values": [email_id]}}, "limit": 1}},
            profile="default",
            bearer_token_override=bearer,
            idempotent=True,
        )
        search_result = extract_graphql_result(result, "searchSynclyEmails")
        emails = (search_result or {}).get("data", [])
        return emails[0] if emails else None

    resolved_thread_id = thread_id
    reply_target = await _fetch_email_by_id(reply_to_email_id) if reply_to_email_id else None
    if not resolved_thread_id and reply_target:
        resolved_thread_id = reply_target.get("threadId")

    if not resolved_thread_id:
        return []

    result = await client.execute(
        "SearchSynclyEmails",
        SEARCH_THREAD_EMAILS_QUERY,
        variables={
            "input": {
                "filters": {"threadId": {"values": [resolved_thread_id]}},
                "limit": 50,
                "sorting": {"field": "messageTimestamp", "order": "asc"},
            }
        },
        profile="default",
        bearer_token_override=bearer,
        idempotent=True,
    )
    search_result = extract_graphql_result(result, "searchSynclyEmails")
    emails = (search_result or {}).get("data", [])
    if not emails and not reply_target:
        return []

    emails = [e for e in emails if not e.get("isDraft")]
    if reply_to_email_id:
        if not reply_target or reply_target.get("isDraft") or reply_target.get("threadId") != resolved_thread_id:
            raise HTTPException(status_code=404, detail="Reply target email was not found in the requested thread")
        if not any(email.get("emailId") == reply_to_email_id for email in emails):
            emails.append(reply_target)
            emails.sort(key=lambda email: email.get("messageTimestamp") or "")

    recent_start = max(0, len(emails) - MAX_RECENT_FULL_BODY_EMAILS)
    reply_target_index = (
        next((index for index, email in enumerate(emails) if email.get("emailId") == reply_to_email_id), None)
        if reply_to_email_id
        else None
    )

    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _load_body(index: int, email: dict[str, Any]) -> dict[str, Any]:
        is_recent = index >= recent_start
        is_reply_target = index == reply_target_index
        if not is_recent and not is_reply_target:
            return email
        email_id = email.get("emailId")
        if not isinstance(email_id, str) or not email_id or email_id != email_id.strip():
            return email
        if not email.get("bodyS3Key"):
            return email
        async with sem:
            try:
                body_data = await client.execute(
                    "SearchEmailBodyById",
                    EMAIL_BODY_BY_ID_QUERY,
                    variables={"input": {"filters": {"ids": {"values": [email_id]}}, "limit": 1}},
                    profile="default",
                    bearer_token_override=bearer,
                    idempotent=True,
                )
                search_result = extract_graphql_result(body_data, "searchSynclyEmails")
                body_rows = search_result.get("data") if isinstance(search_result, dict) else None
                body_email = body_rows[0] if isinstance(body_rows, list) and body_rows else None
                raw = body_email.get("body") if isinstance(body_email, dict) else None
                email["body"] = html_to_plain_text(raw, max_chars=MAX_DRAFT_THREAD_BODY_CHARS) if raw else None
            except ToolError as exc:
                _log_tool_error(f"Failed to fetch email body for {email.get('emailId')}", exc)
                raise
            except (FrameworkError, ValueError):
                logger.debug(f"Failed to fetch email body for {email.get('emailId')}", exc_info=True)
        return email

    return await asyncio.gather(*(_load_body(index, email) for index, email in enumerate(emails)))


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


MAX_RECENT_FULL_BODY_EMAILS = 8
MAX_OLDER_EMAIL_PREVIEW_CHARS = 300


async def _gather_recipient_context(
    recipient_email: str | None,
    credentials: HTTPAuthorizationCredentials | None,
) -> str:
    recipient_email = _validate_optional_email(recipient_email, field_name="recipient_email")
    if not recipient_email:
        return ""

    from tools.records.queries import (
        GET_ACCOUNT_QUERY,
        GET_CONTACT_QUERY,
        SEARCH_SYNCLY_CONTACTS_QUERY,
        SEARCH_SYNCLY_OPPORTUNITIES_QUERY,
    )

    client = await get_graphql_client()
    if client is None:
        return ""

    bearer = credentials.credentials if credentials else None
    recipient_hash = hashlib.sha256(recipient_email.encode()).hexdigest()[:10]

    try:
        try:
            search_result = await client.execute(
                "SearchSynclyContacts",
                SEARCH_SYNCLY_CONTACTS_QUERY,
                variables={"input": {"filters": [{"term": {"email.keyword": recipient_email}}], "limit": 1}},
                profile="default",
                bearer_token_override=bearer,
                idempotent=True,
            )

            contacts = (search_result or {}).get("searchSynclyContacts", {}).get("data", [])
            if not contacts:
                return _prompt_json_block(
                    "recipient_context",
                    {"recipient_email": recipient_email, "contact_found": False},
                )

            contact = contacts[0]
            contact_email = str(contact.get("email") or "").strip()
            if contact_email.lower() != recipient_email.lower():
                return _prompt_json_block(
                    "recipient_context",
                    {"recipient_email": recipient_email, "contact_found": False},
                )
            contact_id = contact.get("contactId")
            account_id = contact.get("accountId")
            if not contact_id:
                return _prompt_json_block(
                    "recipient_context",
                    {"recipient_email": recipient_email, "contact_found": False},
                )

            async def _fetch_contact() -> dict[str, Any] | None:
                try:
                    result = await client.execute(
                        "GetSynclyContact",
                        GET_CONTACT_QUERY,
                        variables={"contactId": contact_id},
                        profile="default",
                        bearer_token_override=bearer,
                        idempotent=True,
                    )
                    return (result or {}).get("synclyContact")
                except ToolError:
                    raise
                except (FrameworkError, ValueError):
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
                        idempotent=True,
                    )
                    return (result or {}).get("synclyAccount")
                except ToolError:
                    raise
                except (FrameworkError, ValueError):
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
                        idempotent=True,
                    )
                    return ((result or {}).get("searchSynclyOpportunities") or {}).get("data") or []
                except ToolError:
                    raise
                except (FrameworkError, ValueError):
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
                        idempotent=True,
                    )
                    return ((result or {}).get("searchSynclyContacts") or {}).get("data") or []
                except ToolError:
                    raise
                except (FrameworkError, ValueError):
                    logger.debug(f"Failed to fetch contacts for account {account_id}", exc_info=True)
                    return []

            contact_result, account_result, open_opps_result, other_contacts_result = await asyncio.gather(
                _fetch_contact(),
                _fetch_account(),
                _fetch_open_opps(),
                _fetch_other_contacts(),
                return_exceptions=True,
            )

            def _default_best_effort_result(label: str, value: Any, default: Any) -> Any:
                if isinstance(value, (asyncio.CancelledError, ToolError)):
                    raise value
                if isinstance(value, (FrameworkError, ValueError, OSError)):
                    logger.debug(f"Failed to fetch {label}", exc_info=(type(value), value, value.__traceback__))
                    return default
                if isinstance(value, BaseException):
                    raise value
                return value

            contact_detail = _default_best_effort_result("contact detail", contact_result, None)
            account_detail = _default_best_effort_result("account detail", account_result, None)
            open_opps = _default_best_effort_result("open opportunities", open_opps_result, [])
            other_contacts = _default_best_effort_result("account contacts", other_contacts_result, [])

            contact_detail = contact_detail if isinstance(contact_detail, dict) else None
            account_detail = account_detail if isinstance(account_detail, dict) else None
            open_opps = open_opps if isinstance(open_opps, list) else []
            other_contacts = other_contacts if isinstance(other_contacts, list) else []

            if not contact_detail:
                return _prompt_json_block(
                    "recipient_context",
                    {
                        "recipient_email": recipient_email,
                        "contact_found": True,
                        "contact": _contact_payload(contact, recipient_email),
                    },
                )

            return _format_recipient_context(contact_detail, account_detail, open_opps, other_contacts, recipient_email)
        except ToolError as exc:
            _log_tool_error(f"Failed to gather recipient context for recipient_hash={recipient_hash}", exc)
            raise
    except ToolError:
        raise
    except (FrameworkError, ValueError):
        # Hash the recipient to preserve PII while still correlating retries.
        logger.warning(
            f"Failed to gather recipient context for recipient_hash={recipient_hash}",
            exc_info=True,
        )
        return ""


def _format_contact_name(c: dict[str, Any]) -> str:
    name = f"{c.get('firstName', '')} {c.get('lastName', '')}".strip()
    title = c.get("title")
    return f"{name} ({title})" if title else name


def _custom_field_value(record: dict[str, Any], field_name: str) -> Any:
    custom_fields = record.get("customFields")
    if not isinstance(custom_fields, dict):
        return None
    value = custom_fields.get(field_name)
    if isinstance(value, dict) and "value" in value:
        return value["value"]
    return value


def _text_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    if isinstance(value, str) and value.strip():
        return [part.strip() for part in value.split(",") if part.strip()]
    return []


def _contact_payload(contact: dict[str, Any], recipient_email: str) -> dict[str, Any]:
    name = f"{contact.get('firstName', '')} {contact.get('lastName', '')}".strip()
    payload: dict[str, Any] = {
        "contact_id": contact.get("contactId") or contact.get("id"),
        "name": name or recipient_email,
        "email": contact.get("email") or recipient_email,
        "title": contact.get("title"),
        "phone": contact.get("phone"),
        "account_id": contact.get("accountId"),
        "account_name": contact.get("accountName"),
    }
    tags = _text_list(_custom_field_value(contact, "contact_tags") or _custom_field_value(contact, "tags"))
    if tags:
        payload["tags"] = tags
    return {key: value for key, value in payload.items() if value not in (None, "", [])}


def _format_recipient_context(
    contact: dict[str, Any],
    account: dict[str, Any] | None,
    open_opps: list[dict[str, Any]],
    other_contacts: list[dict[str, Any]],
    recipient_email: str,
) -> str:
    payload: dict[str, Any] = {
        "recipient_email": recipient_email,
        "contact_found": True,
        "contact": _contact_payload(contact, recipient_email),
    }

    account_name = (account.get("name") or account.get("accountName")) if account else None
    if account and account_name:
        sr = account.get("sourceRecord") or {}
        if isinstance(sr, str):
            try:
                sr = json.loads(sr)
            except (ValueError, TypeError):
                sr = {}

        account_payload: dict[str, Any] = {
            "account_id": account.get("accountId") or contact.get("accountId"),
            "name": account_name,
            "domain": account.get("domain") or account.get("website"),
        }
        health = sr.get("health_flag") or sr.get("Health_Flag__c")
        if health:
            account_payload["health"] = health

        renewal = sr.get("renewal_date") or sr.get("Renewal_Date__c")
        if renewal:
            account_payload["renewal_date"] = renewal

        revenue = sr.get("revenue") or sr.get("AnnualRevenue")
        if revenue is not None:
            try:
                account_payload["revenue"] = f"${float(revenue):,.0f}"
            except (ValueError, TypeError):
                account_payload["revenue"] = revenue
        payload["account"] = account_payload

    if open_opps:
        opportunities: list[dict[str, Any]] = []
        for opp in open_opps[:3]:
            opportunity: dict[str, Any] = {
                "name": opp.get("name", "Unnamed"),
                "stage": opp.get("stageName"),
                "close_date": opp.get("closeDate"),
            }
            amount = opp.get("amount")
            if amount is not None:
                try:
                    opportunity["amount"] = f"${float(amount):,.0f}"
                except (ValueError, TypeError):
                    opportunity["amount"] = amount
            opportunities.append(opportunity)
        payload["open_opportunities"] = opportunities

    filtered_contacts = [c for c in other_contacts if c.get("email") and c["email"].lower() != recipient_email.lower()]
    if filtered_contacts:
        payload["other_contacts"] = [_format_contact_name(c) for c in filtered_contacts[:5]]

    return _prompt_json_block("recipient_context", payload)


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
        thread_messages: list[dict[str, Any]] = []
        reply_target_id = request.reply_to_email_id
        for i, email in enumerate(thread_emails):
            from_addr = _flatten_address_list(email.get("from")) or "Unknown"
            to_addr = _flatten_address_list(email.get("to")) or "Unknown"
            is_recent = i >= total - MAX_RECENT_FULL_BODY_EMAILS
            is_reply_target = bool(reply_target_id and email.get("emailId") == reply_target_id)
            body = email.get("body") or email.get("preview") or ""
            if not is_recent and not is_reply_target and body:
                body = body[:MAX_OLDER_EMAIL_PREVIEW_CHARS] + (
                    "..." if len(body) > MAX_OLDER_EMAIL_PREVIEW_CHARS else ""
                )
            thread_messages.append(
                {
                    "from": from_addr,
                    "to": to_addr,
                    "date": email.get("messageTimestamp", ""),
                    "subject": email.get("subject") or "(no subject)",
                    "body": body or "(no content)",
                }
            )
        parts.append("")
        parts.append("<email_thread_json>")
        parts.append(_json_for_prompt({"messages": thread_messages}))
        parts.append("</email_thread_json>")

    instructions_payload: dict[str, Any] = {
        "output_contract": (
            "Output ONLY the email body; no subject line, no preamble, no formal signature block. "
            "End with a natural sign-off and the sender's first name. Subject and recipients are handled by the UI."
        )
    }
    if thread_emails:
        target = None
        if request.reply_to_email_id:
            target = next(
                (e for e in thread_emails if e.get("emailId") == request.reply_to_email_id),
                None,
            )
        if target:
            instructions_payload["task"] = "Reply to the explicit reply_target email. Match tone and formality."
            target_from = _flatten_address_list(target.get("from")) or "Unknown"
            instructions_payload["reply_target"] = {
                "from": target_from,
                "subject": target.get("subject") or "(no subject)",
            }
        else:
            instructions_payload["task"] = "Reply to the most recent email in the thread. Match tone and formality."
    else:
        instructions_payload["task"] = "Draft an appropriate email reply based on the available context."
    if request.instructions:
        instructions_payload["additional_instructions"] = request.instructions
    parts.append("")
    parts.append("<instructions_json>")
    parts.append(_json_for_prompt(instructions_payload))
    parts.append("</instructions_json>")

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
    except ToolError as exc:
        _log_tool_error("Failed to gather thread participants", exc)
        raise
    except (FrameworkError, ValueError, ImportError):
        logger.debug("Failed to gather thread participants", exc_info=True)
        return ""

    if not participants:
        return ""

    return _prompt_json_block("thread_participants", {"participants": participants})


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


_REPLY_DRAFT_MARKER_RE = re.compile(r"</?draft_email\b[^>]*>", re.IGNORECASE)
_REPLY_PREAMBLE_RE = re.compile(r"^\s*here(?:'s| is)\s+your\s+draft\b[^\n:]*:[^\S\n]*\n+", re.IGNORECASE)


def _parse_reply_draft(text: str) -> str:
    """Validate the reply agent's free-text body contract.

    The reply role outputs plain email body text only. Strip a leading
    "Here is your draft:" preamble and any stray ``<draft_email>`` markers that
    the shared chat skill can leak, then enforce a non-empty body with the same
    loud error compose raises for an empty body.
    """
    body = _REPLY_DRAFT_MARKER_RE.sub("", text)
    body = _REPLY_PREAMBLE_RE.sub("", body, count=1).strip()
    if not body:
        logger.warning(
            "event=email.reply_draft.empty_body Reply draft collapsed to empty after stripping preamble/markers"
        )
        raise HTTPException(status_code=500, detail="Email drafting agent returned an empty body")
    return body


async def _build_draft_request_context(
    *,
    user: Any,
    user_settings: dict[str, Any],
    user_profile: dict[str, Any],
    system_prompt: str,
    sender_name: str | None = None,
    sender_email: str | None = None,
) -> RuntimeContext:
    """Build the runtime context shared by all draft endpoints.

    KB / skill / artifact catalog blocks are NOT injected here — the agent
    builds them itself via the registered ``available_<r>s`` prompt blocks
    once ``agent.run()`` binds its agent_id contextvar.
    """
    request_context = RuntimeContext(
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        system_prompt_override=system_prompt,
        user_company=getattr(user, "tenant_name", None),
    )
    if sender_name or user.name:
        request_context.user_name = sender_name or user.name
    if sender_email or user.email:
        request_context.user_email = sender_email or user.email

    if user_profile.get("title"):
        request_context.user_title = user_profile["title"]
    if user_profile.get("department"):
        request_context.user_department = user_profile["department"]
    if user_profile.get("is_manager"):
        request_context.user_is_manager = True

    personalization = extract_personalization(user_settings)
    if personalization is not None:
        request_context.personalization = personalization

    return request_context


async def _run_draft_agent(
    agent_input: str,
    request_context: RuntimeContext,
    *,
    user_id: str,
    user_prompt: str | None,
    max_turns: int = 8,
) -> str:
    """Run MainAgent for drafting and return the root final text result."""
    from app.endpoints.shared import require_main_agent
    from framework.models.executable import EventType
    from framework.utils.event_collection import get_end_event_result

    agent = await require_main_agent(detail="Email drafting agent not available")

    final_result: Any = None
    saw_final_result = False
    async for event in agent.run(
        input=agent_input,
        user_id=user_id,
        conversation_id=None,
        stream=False,
        verbose=False,
        selected_tools=DRAFT_AGENT_SELECTED_TOOLS,
        max_turns=max_turns,
        enable_reflection=False,
        request_context=request_context,
        guardrail_user_prompt=user_prompt,
    ):
        if event.type == EventType.ERROR:
            logger.error(f"Agent error during draft: {redact_text(str(event.content))}")
            raise HTTPException(status_code=500, detail="Failed to generate draft")
        has_result, result = get_end_event_result(event)
        if has_result and event.parent_call_id is None:
            final_result = result
            saw_final_result = True

    if not saw_final_result:
        raise HTTPException(status_code=500, detail="Agent did not produce a final draft")
    if not isinstance(final_result, str):
        raise HTTPException(status_code=500, detail="Agent produced invalid draft")
    draft_text = final_result.strip()
    if not draft_text:
        raise HTTPException(status_code=500, detail="Agent produced empty draft")

    return draft_text


async def _load_user_context(user: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load user settings (personalization) and profile (title, department) in parallel."""
    from framework.services.settings_service import get_settings_service

    async def _load_settings() -> dict[str, Any]:
        try:
            svc = await get_settings_service()
            settings = await svc.get_settings(user_id=user.user_id)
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
                idempotent=True,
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
        except ToolError as exc:
            _log_tool_error("Failed to load user profile for draft-reply", exc)
            raise
        except (FrameworkError, ValueError):
            logger.debug("Failed to load user profile for draft-reply", exc_info=True)
            return {}

    settings, profile = await asyncio.gather(_load_settings(), _load_profile())
    return settings, profile


@router.post("/draft-reply", response_model=DraftReplyResponse)
async def draft_reply_with_ai(
    request: DraftReplyRequest,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> DraftReplyResponse:
    from app.endpoints.request_context import set_request_tool_context

    await set_request_tool_context(current_user=user, credentials=credentials)
    request.validate_has_thread_reference()

    thread_emails, (user_settings, user_profile) = await asyncio.gather(
        _fetch_thread_emails(request.thread_id, request.reply_to_email_id, credentials),
        _load_user_context(user),
    )
    if not thread_emails:
        raise HTTPException(status_code=404, detail="Email thread not found or no messages available")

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
    reply_threading = _build_reply_threading_metadata(request, thread_emails, resolved_thread_id)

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

    draft_text = await _run_draft_agent(
        agent_input,
        request_context,
        user_id=user.user_id,
        user_prompt=request.instructions,
    )
    reply_body = _parse_reply_draft(draft_text)
    return DraftReplyResponse(
        success=True,
        body=_text_to_html_paragraphs(reply_body),
        thread_id=reply_threading["thread_id"],
        reply_to_email_id=reply_threading["reply_to_email_id"],
        in_reply_to=reply_threading["in_reply_to"],
        references=reply_threading["references"],
        message="Draft generated successfully.",
    )


# ---------------------------------------------------------------------------
# Draft Email (New Composition)
# ---------------------------------------------------------------------------

_DRAFT_EMAIL_ROLE = """You compose new emails on behalf of the sender.

<pre_compiled_context>
If context about the recipient or their account is provided below, use it directly — do not \
re-fetch with tools. Call tools only for information beyond what is provided.
</pre_compiled_context>

<output_rules>
Output valid JSON with exactly these keys:
- "subject": a clear, factual subject line specific to the email's purpose. Not clickbait.
- "body": the email body text. No formal signature block — but end with a \
natural sign-off and the sender's first name (e.g., "Best,\nJustin").
- "to": recipient email address, or null if unknown.
- "cc": CC email addresses (comma-separated), or null if none.
- "bcc": BCC email addresses (comma-separated), or null if none.

No preamble, no markdown fences, no explanation — just the JSON object.
Do not send, save, update, delete, or manage emails from this endpoint. Draft JSON only.
</output_rules>

"""

_DRAFT_EMAIL_SKILL_CONTENT = _load_endpoint_skill("email-drafting", variant="compose")

_DRAFT_EMAIL_ROLE_FULL = _DRAFT_EMAIL_ROLE + "\n\n" + _DRAFT_EMAIL_SKILL_CONTENT

_draft_email_prompt_result = build_prompt(
    blocks=["role", "tool_guidance", "error_handling"],
    agent_name=MAIN_AGENT_NAME,
    role="agent",
    block_overrides={"role": {"content": _DRAFT_EMAIL_ROLE_FULL}},
)
DRAFT_EMAIL_SYSTEM_PROMPT = _draft_email_prompt_result.prompt


class DraftEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instructions: str = Field(..., min_length=1, max_length=MAX_DRAFT_INSTRUCTIONS_CHARS)
    recipient_email: str | None = Field(default=None, max_length=MAX_DRAFT_EMAIL_CHARS)
    sender_name: str | None = Field(default=None, max_length=200)
    sender_email: str | None = Field(default=None, max_length=MAX_DRAFT_EMAIL_CHARS)

    def validate_contract(self) -> None:
        self.instructions = self.instructions.strip()
        self.recipient_email = _validate_optional_email(self.recipient_email, field_name="recipient_email")
        self.sender_name = _optional_free_text(self.sender_name)
        self.sender_email = _validate_optional_email(self.sender_email, field_name="sender_email")
        if not self.instructions:
            raise HTTPException(status_code=400, detail="instructions is required")


class DraftEmailResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    success: bool
    subject: str | None = None
    body: str | None = None
    to: str | None = None
    cc: str | None = None
    bcc: str | None = None
    message: str


def _parse_structured_draft(text: str) -> dict[str, Any]:
    """Parse the compose agent's exact JSON response contract."""
    try:
        parsed = json.loads(text.strip())
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="Email drafting agent returned invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=500, detail="Email drafting agent returned invalid JSON")

    expected_fields = {"subject", "body", "to", "cc", "bcc"}
    if set(parsed) != expected_fields:
        raise HTTPException(status_code=500, detail="Email drafting agent returned an unexpected JSON shape")
    if not isinstance(parsed["body"], str) or not parsed["body"].strip():
        raise HTTPException(status_code=500, detail="Email drafting agent returned an empty body")
    for field in ("subject", "to", "cc", "bcc"):
        if parsed[field] is not None and not isinstance(parsed[field], str):
            raise HTTPException(status_code=500, detail=f"Email drafting agent returned invalid {field}")
    return parsed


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
    parts.append("<instructions_json>")
    parts.append(
        _json_for_prompt(
            {
                "instructions": request.instructions,
                "output_contract": (
                    "Output valid JSON with keys: subject, body, to, cc, bcc. "
                    "Use null for any field you cannot determine. No preamble or markdown."
                ),
            }
        )
    )
    parts.append("</instructions_json>")

    return "\n".join(parts)


@router.post("/draft-email", response_model=DraftEmailResponse)
async def draft_email_with_ai(
    request: DraftEmailRequest,
    user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> DraftEmailResponse:
    from app.endpoints.request_context import set_request_tool_context

    await set_request_tool_context(current_user=user, credentials=credentials)
    request.validate_contract()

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

    draft_text = await _run_draft_agent(
        agent_input,
        request_context,
        user_id=user.user_id,
        user_prompt=request.instructions,
    )

    parsed = _parse_structured_draft(draft_text)
    return DraftEmailResponse(
        success=True,
        subject=parsed["subject"],
        body=_text_to_html_paragraphs(parsed["body"]),
        to=parsed["to"],
        cc=parsed["cc"],
        bcc=parsed["bcc"],
        message="Draft generated successfully.",
    )
