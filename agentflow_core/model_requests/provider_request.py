"""Credential-free provider request snapshots and stable request digests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import hashlib
import json
from typing import Any

from agentflow_core.security.redaction import is_sensitive_key, redact_text


@dataclass(frozen=True)
class NativeRequestSnapshot:
    """The final JSON request semantics, excluding transport credentials and headers."""

    method: str
    url: str
    body: dict[str, Any]


NativeRequestObserver = Callable[[NativeRequestSnapshot], Awaitable[None]]

# Large enough that no real provider request is truncated, while still bounding
# a pathological value. redact_text's cap is a diagnostic-sized default; this
# snapshot is a record, and a truncated record is a lost one.
_PROVIDER_REQUEST_MAX_STRING = 1 << 22


def scrubbed_provider_value(value: Any) -> Any:
    """Remove credentials from a provider request without bounding the payload.

    Deliberately not :func:`redact_value`: that caps string length, item counts
    and depth, which is right for a diagnostic and wrong here. This snapshot is
    the only record of what actually went to the provider, so an elided tool
    schema or a clipped message is a lost record, not a smaller one.

    Two scrubs, because credentials arrive two ways: as their own keys
    (``api_key``, ``aws_secret_access_key``), which are dropped, and embedded in
    string values such as a URL's ``?api_key=`` query parameter, which
    :func:`redact_text` rewrites in place.
    """
    if isinstance(value, dict):
        return {key: scrubbed_provider_value(item) for key, item in value.items() if not is_sensitive_key(str(key))}
    if isinstance(value, (list, tuple)):
        return [scrubbed_provider_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value, max_chars=_PROVIDER_REQUEST_MAX_STRING)
    return value


def provider_request_snapshot(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return the whole provider request, minus every credential it carried."""
    sanitized = scrubbed_provider_value(dict(params))
    return sanitized if isinstance(sanitized, dict) else {}


def provider_request_digest(params: Mapping[str, Any]) -> str:
    snapshot = provider_request_snapshot(params)
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def provider_reasoning_effort(params: Mapping[str, Any]) -> str | None:
    """The effort actually carried by a provider request.

    Direct Chat Completions providers carry it as top-level ``reasoning_effort``;
    Responses and OpenRouter carry it inside the ``reasoning`` object, so reading
    only the top-level field reports ``None`` for every such request that did reason.
    """
    effort = params.get("reasoning_effort")
    if effort is None and isinstance(params.get("reasoning"), Mapping):
        effort = params["reasoning"].get("effort")
    return effort if isinstance(effort, str) else None
