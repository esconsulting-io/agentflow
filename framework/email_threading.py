"""Helpers for email threading metadata."""

from __future__ import annotations

from typing import Any

MESSAGE_ID_HEADER = "Message-ID"
REFERENCES_HEADER = "References"
MICROSOFT_EMAIL_SOURCE = "microsoft"


def email_header_value(email: dict[str, Any], header_name: str) -> str | None:
    headers = email.get("headers")
    if not isinstance(headers, list):
        return None

    expected = header_name.lower()
    for header in headers:
        if not isinstance(header, dict):
            continue
        name = header.get("name")
        value = header.get("value")
        if isinstance(name, str) and name.lower() == expected and isinstance(value, str) and value.strip():
            return value.strip()
    return None


def email_rfc_message_id(email: dict[str, Any]) -> str | None:
    return email_header_value(email, MESSAGE_ID_HEADER)


def email_references(email: dict[str, Any]) -> str | None:
    return email_header_value(email, REFERENCES_HEADER)


def is_microsoft_email(email: dict[str, Any]) -> bool:
    return email.get("source") == MICROSOFT_EMAIL_SOURCE


def references_with_parent(existing_references: str | None, parent_message_id: str) -> str:
    tokens = existing_references.split() if existing_references else []
    if parent_message_id not in tokens:
        tokens.append(parent_message_id)
    return " ".join(tokens)


def reply_threading_from_email(email: dict[str, Any]) -> tuple[str, str | None]:
    if is_microsoft_email(email):
        provider_message_id = email.get("messageId")
        if (
            isinstance(provider_message_id, str)
            and provider_message_id
            and provider_message_id == provider_message_id.strip()
        ):
            return provider_message_id, None
        raise ValueError("Reply target email is missing a Microsoft provider message ID")

    rfc_message_id = email_rfc_message_id(email)
    if rfc_message_id:
        return rfc_message_id, references_with_parent(email_references(email), rfc_message_id)

    raise ValueError("Reply target email is missing an RFC Message-ID header")
