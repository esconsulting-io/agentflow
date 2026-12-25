"""Request identity headers (``x-agentflow-*`` and their ``snc-*`` aliases) and selected-scope headers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from fastapi import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.scope_headers import (
    IncompleteSelectedScopeHeaders,
    InvalidSelectedScopeHeaders,
    selected_scope_ref_from_headers,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.utils.validation import is_exact_str


@dataclass(frozen=True)
class IdentityHeader:
    """A request identity header, read under its AgentFlow name or its accepted ``snc-*`` alias."""

    name: str
    alias: str


@dataclass(frozen=True)
class IdentityHeaderValue:
    """The raw value of an identity header and the header name the caller sent it under."""

    sent_as: str
    value: str


TENANT_HEADER = IdentityHeader(name="x-agentflow-tenant", alias="snc-tenant")
USER_ID_HEADER = IdentityHeader(name="x-agentflow-user-id", alias="snc-userid")


def _require_unpadded_header(value: str | None, *, header_name: str) -> str:
    """Require a non-empty header without repairing its identity."""
    if not is_exact_str(value):
        raise ApiError(
            403, ErrorCode.IDENTITY_HEADER_INVALID, f"{header_name} header must be a non-empty string without padding."
        )
    return value


def read_identity_header(request: Request | None, header: IdentityHeader) -> IdentityHeaderValue | None:
    """Return the raw identity header value sent under ``header.name`` or ``header.alias``.

    Both names may be sent together only with byte-identical values; differing values are
    rejected with 400 because the caller's intended identity is ambiguous.
    """
    if request is None:
        return None
    named_value = request.headers.get(header.name)
    alias_value = request.headers.get(header.alias)
    if named_value is not None and alias_value is not None and named_value != alias_value:
        raise ApiError(
            400,
            ErrorCode.IDENTITY_HEADER_CONFLICT,
            f"Conflicting {header.name} and {header.alias} headers: send one value under {header.name}.",
        )
    if named_value is not None:
        return IdentityHeaderValue(sent_as=header.name, value=named_value)
    if alias_value is not None:
        return IdentityHeaderValue(sent_as=header.alias, value=alias_value)
    return None


def _require_unpadded_identity_header(header: IdentityHeaderValue) -> str:
    return _require_unpadded_header(header.value, header_name=header.sent_as)


def _optional_identity_header_value(request: Request | None, header: IdentityHeader) -> str | None:
    sent = read_identity_header(request, header)
    if sent is None or not sent.value.strip():
        return None
    return sent.value.strip()


def _optional_header_value(request: Request | None, header_name: str) -> str | None:
    if request is None:
        return None
    value = request.headers.get(header_name)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def selected_scope_from_headers(request: Request) -> Any | None:
    try:
        return selected_scope_ref_from_headers(request)
    except IncompleteSelectedScopeHeaders as exc:
        raise ApiError(
            403, ErrorCode.SCOPE_HEADERS_INCOMPLETE, "Tenant-scoped requests require complete selected scope headers."
        ) from exc
    except InvalidSelectedScopeHeaders as exc:
        raise ApiError(403, ErrorCode.SCOPE_HEADERS_INVALID, "Selected scope headers are invalid.") from exc


_selected_scope_from_headers = selected_scope_from_headers
