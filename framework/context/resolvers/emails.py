"""
Email entity resolver - resolves @ mention refs for emails and email threads.

The chat client sends selected email objects as context_refs. This resolver
turns those refs into compact prompt context so the model can reason about the
specific email or thread the user dropped into the input.
"""

from __future__ import annotations

import asyncio
from html import unescape
import re
from typing import Any

from bs4 import BeautifulSoup

from framework.context.entity_resolvers import entity_resolver
from framework.email_threading import email_references, email_rfc_message_id
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.prompts.utils import xml_attr
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

EMAIL_CONTEXT_RESOLVER_MAX_CONCURRENCY = 6
EMAIL_THREAD_LIMIT = 12
EMAIL_BODY_EXCERPT_CHARS = 2000


EMAIL_BY_ID_QUERY = """
query ResolveMentionEmail($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      headers { name value }
      subject
      direction
      messageTimestamp
      threadId
      bodyS3Key
      body
      preview
      snippet
      from { name email }
      to { name email }
      cc { name email }
      accounts { accountId accountName }
      hasAttachments
      attachments { id fileName contentType sizeBytes isInline }
    }
  }
}
"""


EMAIL_THREAD_QUERY = """
query ResolveMentionEmailThread($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      messageId
      headers { name value }
      subject
      direction
      messageTimestamp
      threadId
      bodyS3Key
      body
      preview
      snippet
      from { name email }
      to { name email }
      cc { name email }
      accounts { accountId accountName }
      hasAttachments
    }
    pagination { total }
  }
}
"""


def _strip_html(raw: str, *, max_chars: int = EMAIL_BODY_EXCERPT_CHARS) -> str:
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    text = unescape(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = text.strip()
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "..."
    return text


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _recipient_labels(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    labels: list[str] = []
    for recipient in value:
        if not isinstance(recipient, dict):
            continue
        email = _clean(recipient.get("email"))
        name = _clean(recipient.get("name"))
        if name and email and name.lower() != email.lower():
            labels.append(f"{name} <{email}>")
        elif email:
            labels.append(email)
        elif name:
            labels.append(name)
    return labels


def _body_fallback(email: dict[str, Any]) -> str:
    return _clean(email.get("preview") or email.get("snippet"))


async def _fetch_body_excerpt(email: dict[str, Any]) -> str:
    raw_body = email.get("body")
    if isinstance(raw_body, str) and raw_body.strip():
        return _strip_html(raw_body)
    return _body_fallback(email)


def _email_id(email: dict[str, Any], fallback: str) -> str:
    return _clean(email.get("emailId") or fallback)


def _format_account_line(email: dict[str, Any]) -> str | None:
    accounts = email.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        return None
    account = next((a for a in accounts if isinstance(a, dict)), None)
    if not account:
        return None
    name = _clean(account.get("accountName"))
    account_id = _clean(account.get("accountId"))
    if name and account_id:
        return f"{name} ({account_id})"
    return name or account_id or None


def _append_email_fields(lines: list[str], email: dict[str, Any], *, body_excerpt: str | None = None) -> None:
    if email.get("emailId"):
        lines.append(f"- Email ID: {email['emailId']}")
    if email.get("messageId"):
        lines.append(f"- Provider message ID: {email['messageId']}")
    rfc_message_id = email_rfc_message_id(email)
    if rfc_message_id:
        lines.append(f"- RFC Message-ID: {rfc_message_id}")
    references = email_references(email)
    if references:
        lines.append(f"- References: {references}")
    subject = _clean(email.get("subject")) or "(no subject)"
    lines.append(f"- Subject: {subject}")
    if email.get("direction"):
        lines.append(f"- Direction: {email['direction']}")
    if email.get("messageTimestamp"):
        lines.append(f"- Timestamp: {email['messageTimestamp']}")
    if email.get("threadId"):
        lines.append(f"- Thread ID: {email['threadId']}")
    from_labels = _recipient_labels(email.get("from"))
    if from_labels:
        lines.append(f"- From: {', '.join(from_labels)}")
    to_labels = _recipient_labels(email.get("to"))
    if to_labels:
        lines.append(f"- To: {', '.join(to_labels[:8])}")
    cc_labels = _recipient_labels(email.get("cc"))
    if cc_labels:
        lines.append(f"- Cc: {', '.join(cc_labels[:8])}")
    account_line = _format_account_line(email)
    if account_line:
        lines.append(f"- Linked account: {account_line}")
    if email.get("hasAttachments"):
        attachments = email.get("attachments")
        if isinstance(attachments, list) and attachments:
            filenames = [_clean(a.get("fileName")) for a in attachments if isinstance(a, dict)]
            filenames = [name for name in filenames if name]
            if filenames:
                lines.append(f"- Attachments: {', '.join(filenames[:6])}")
            else:
                lines.append("- Has attachments: true")
        else:
            lines.append("- Has attachments: true")
    if body_excerpt:
        lines.append(f"- Body excerpt: {body_excerpt}")
    else:
        preview = _clean(email.get("preview") or email.get("snippet"))
        if preview:
            lines.append(f"- Preview: {preview}")


async def _resolve_email(ref: dict[str, Any]) -> dict[str, Any] | None:
    email_id = _clean(ref.get("ref_id"))
    if not email_id:
        return None
    try:
        data = await execute_graphql(
            "ResolveMentionEmail",
            EMAIL_BY_ID_QUERY,
            variables={"input": {"filters": {"ids": {"values": [email_id]}}, "limit": 1}},
            tool_name="email_entity_resolver",
        )
        payload = data.get("searchSynclyEmails") if isinstance(data, dict) else None
        emails = payload.get("data") if isinstance(payload, dict) else None
        email = emails[0] if isinstance(emails, list) and emails else None
        if not isinstance(email, dict):
            return None
        body_excerpt = await _fetch_body_excerpt(email)
        subject = _clean(ref.get("label") or email.get("subject")) or "Email"
        resolved_id = _email_id(email, email_id)
        lines = [f'<email_context id="{xml_attr(resolved_id)}" name="{xml_attr(subject)}">']
        _append_email_fields(lines, email, body_excerpt=body_excerpt)
        lines.append("</email_context>")
        return {
            "system": "emails",
            "type": "email",
            "id": resolved_id,
            "name": subject,
            "content": "\n".join(lines),
        }
    except (RuntimeError, ValueError, TypeError, KeyError, ToolError) as exc:
        logger.warning(f"Failed to resolve email mention {email_id}: {exc}")
        return None


async def _hydrate_thread_bodies(emails: list[dict[str, Any]]) -> list[str]:
    sem = asyncio.Semaphore(EMAIL_CONTEXT_RESOLVER_MAX_CONCURRENCY)

    async def _bounded(email: dict[str, Any]) -> str:
        async with sem:
            return await _fetch_body_excerpt(email)

    results = await asyncio.gather(*(_bounded(email) for email in emails), return_exceptions=True)
    excerpts: list[str] = []
    for email, result in zip(emails, results, strict=True):
        if isinstance(result, Exception):
            logger.debug(f"Failed to hydrate email thread body for mention context: {result}")
            excerpts.append(_body_fallback(email))
        else:
            excerpts.append(result)
    return excerpts


async def _resolve_email_thread(ref: dict[str, Any]) -> dict[str, Any] | None:
    thread_id = _clean(ref.get("ref_id"))
    if not thread_id:
        return None
    try:
        data = await execute_graphql(
            "ResolveMentionEmailThread",
            EMAIL_THREAD_QUERY,
            variables={
                "input": {
                    "filters": {"threadId": {"values": [thread_id]}},
                    "limit": EMAIL_THREAD_LIMIT,
                    "sorting": {"field": "messageTimestamp", "order": "asc"},
                }
            },
            tool_name="email_entity_resolver",
        )
        payload = data.get("searchSynclyEmails") if isinstance(data, dict) else None
        raw_emails = payload.get("data") if isinstance(payload, dict) else None
        emails = [e for e in raw_emails or [] if isinstance(e, dict)]
        if not emails:
            return None

        body_excerpts = await _hydrate_thread_bodies(emails)
        thread_name = (
            _clean(ref.get("label") or emails[-1].get("subject") or emails[0].get("subject")) or "Email thread"
        )
        lines = [f'<email_thread_context id="{xml_attr(thread_id)}" name="{xml_attr(thread_name)}">']
        total = payload.get("pagination", {}).get("total") if isinstance(payload.get("pagination"), dict) else None
        if total:
            lines.append(f"- Total emails in thread: {total}")
        account_line = next((line for line in (_format_account_line(email) for email in emails) if line), None)
        if account_line:
            lines.append(f"- Linked account: {account_line}")
        lines.append("- Messages:")
        for index, (email, body_excerpt) in enumerate(zip(emails, body_excerpts, strict=True), start=1):
            subject = _clean(email.get("subject")) or "(no subject)"
            timestamp = _clean(email.get("messageTimestamp"))
            sender = ", ".join(_recipient_labels(email.get("from"))[:2])
            direction = _clean(email.get("direction"))
            email_id = _clean(email.get("emailId"))
            provider_message_id = _clean(email.get("messageId"))
            rfc_message_id = email_rfc_message_id(email)
            references = email_references(email)
            header_parts = [part for part in (timestamp, direction, sender, subject) if part]
            lines.append(f"  {index}. {' | '.join(header_parts)}")
            if email_id:
                lines.append(f"     Email ID: {email_id}")
            if provider_message_id:
                lines.append(f"     Provider message ID: {provider_message_id}")
            if rfc_message_id:
                lines.append(f"     RFC Message-ID: {rfc_message_id}")
            if references:
                lines.append(f"     References: {references}")
            if body_excerpt:
                lines.append(f"     Excerpt: {body_excerpt}")
        lines.append("</email_thread_context>")
        return {
            "system": "emails",
            "type": "email_thread",
            "id": thread_id,
            "name": thread_name,
            "content": "\n".join(lines),
        }
    except (RuntimeError, ValueError, TypeError, KeyError, ToolError) as exc:
        logger.warning(f"Failed to resolve email thread mention {thread_id}: {exc}")
        return None


@entity_resolver("emails")
async def resolve_email_entities(refs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve email and email_thread @ mentions via GraphQL."""
    sem = asyncio.Semaphore(EMAIL_CONTEXT_RESOLVER_MAX_CONCURRENCY)

    async def _resolve_bounded(ref: dict[str, Any]) -> dict[str, Any] | None:
        ref_type = _clean(ref.get("ref_type")).replace("-", "_").lower()
        async with sem:
            if ref_type == "email":
                return await _resolve_email(ref)
            if ref_type in {"email_thread", "thread"}:
                return await _resolve_email_thread(ref)
        logger.warning(f"Unknown email entity type for context resolution: {ref_type}")
        return None

    results = await asyncio.gather(*(_resolve_bounded(ref) for ref in refs), return_exceptions=True)
    return [result for result in results if isinstance(result, dict)]
