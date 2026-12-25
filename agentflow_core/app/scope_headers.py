"""Exact parsing for the selected-scope HTTP header contract."""

from __future__ import annotations

from starlette.requests import Request

from agentflow_core.plugins.contracts import ScopeRef

AGENTFLOW_SCOPE_PROVIDER_HEADER = "x-agentflow-scope-provider"
AGENTFLOW_SCOPE_TYPE_HEADER = "x-agentflow-scope-type"
AGENTFLOW_SCOPE_ID_HEADER = "x-agentflow-scope-id"
AGENTFLOW_SCOPE_PATH_HEADER = "x-agentflow-scope-path"

_REQUIRED_SCOPE_HEADERS = (
    AGENTFLOW_SCOPE_PROVIDER_HEADER,
    AGENTFLOW_SCOPE_TYPE_HEADER,
    AGENTFLOW_SCOPE_ID_HEADER,
)


class IncompleteSelectedScopeHeaders(ValueError):
    """Some, but not all, selected-scope identity headers were supplied."""


class InvalidSelectedScopeHeaders(ValueError):
    """Selected-scope identity headers violate the exact string contract."""


def selected_scope_headers_present(request: Request | None) -> bool:
    return request is not None and any(header in request.headers for header in _REQUIRED_SCOPE_HEADERS)


def selected_scope_ref_from_headers(request: Request) -> ScopeRef | None:
    """Return the exact selected leaf, rejecting incomplete or repaired values."""

    values = tuple(request.headers.get(header) for header in _REQUIRED_SCOPE_HEADERS)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise IncompleteSelectedScopeHeaders
    if any(not value or value != value.strip() for value in values if value is not None):
        raise InvalidSelectedScopeHeaders
    provider, scope_type, scope_id = values
    if provider is None or scope_type is None or scope_id is None:
        raise RuntimeError("selected scope headers were validated as complete")
    try:
        return ScopeRef(provider=provider, scope_type=scope_type, scope_id=scope_id)
    except ValueError as exc:
        raise InvalidSelectedScopeHeaders from exc


__all__ = [
    "AGENTFLOW_SCOPE_ID_HEADER",
    "AGENTFLOW_SCOPE_PATH_HEADER",
    "AGENTFLOW_SCOPE_PROVIDER_HEADER",
    "AGENTFLOW_SCOPE_TYPE_HEADER",
    "IncompleteSelectedScopeHeaders",
    "InvalidSelectedScopeHeaders",
    "selected_scope_headers_present",
    "selected_scope_ref_from_headers",
]
