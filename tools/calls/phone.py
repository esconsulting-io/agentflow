"""Strict E.164 phone normalization shared by call_tools and call_state.

State store keys and outbound Vapi payloads use the same normalized form so
lookups by phone number land on the same key the API received.
"""

import re

from framework.exceptions import ToolError

E164_PHONE_PATTERN = r"^\+[1-9]\d{7,14}$"
_E164_PHONE_RE = re.compile(E164_PHONE_PATTERN)
_PHONE_ALLOWED_CHARS_RE = re.compile(r"^[+()\-.\s\d]+$")
_PHONE_EXTENSION_RE = re.compile(r"(?:\bext\b|extension|[;,#]|(?:^|\s)x\s*\d)", re.IGNORECASE)


def normalize_phone_number(phone_number: str, *, tool_name: str) -> str:
    """Normalize an arbitrary phone string to strict E.164 form.

    Args:
        phone_number: caller-supplied phone string.
        tool_name: identifier of the calling tool/endpoint, attached to any
            ``ToolError`` raised so the framework can attribute the failure.

    Raises:
        ToolError: if the input cannot be coerced to E.164 (validation error).
    """
    if not isinstance(phone_number, str):
        raise ToolError(
            "phone_number must be a string in E.164 format, e.g. +14155551234",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )

    raw_phone = phone_number.strip()
    if not raw_phone:
        raise ToolError(
            "phone_number is required in E.164 format, e.g. +14155551234",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    if _PHONE_EXTENSION_RE.search(raw_phone):
        raise ToolError(
            "phone_number must not include extensions; use E.164 format, e.g. +14155551234",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    if not _PHONE_ALLOWED_CHARS_RE.fullmatch(raw_phone):
        raise ToolError(
            "phone_number contains unsupported characters; use E.164 format, e.g. +14155551234",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )

    normalized = re.sub(r"[\s().-]", "", raw_phone)
    if normalized.startswith("00"):
        normalized = f"+{normalized[2:]}"
    if not _E164_PHONE_RE.fullmatch(normalized):
        raise ToolError(
            "phone_number must be E.164 format with country code, e.g. +14155551234",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    return normalized
