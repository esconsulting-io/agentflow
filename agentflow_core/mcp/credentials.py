"""MCP credential policy and encrypted payload helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import re
from typing import Any, cast

from agentflow_core.credential_binding import secret_associated_data
from agentflow_core.mcp_contract import (
    AUTH_TYPES,
    CREDENTIAL_SCOPES,
    MCP_CREDENTIAL_STATUSES,
    AuthType,
    CredentialScope,
    McpCredentialStatus,
    validate_header_name,
    validate_oauth_credential_payload,
    validate_uuid_string,
)
from agentflow_core.utils.encryption import get_encryption_service

_ENCRYPTED_MCP_CREDENTIALS_MARKER = "agentflow.encrypted_mcp_credentials.v1"
_ENCRYPTED_MCP_SERVER_SECRET_MARKER = "agentflow.encrypted_mcp_server_secret.v1"
_HEADER_VALUE_CONTROL_RE = re.compile(r"[\u0000-\u001f\u007f]")


class McpCredentialError(ValueError):
    """Raised when an MCP credential cannot satisfy a runtime policy."""


def _is_encrypted_mcp_payload(value: Any) -> bool:
    return isinstance(value, dict) and value.get("__type") == _ENCRYPTED_MCP_CREDENTIALS_MARKER


def encrypt_mcp_server_secret(plaintext: str | None, *, server_id: str) -> str | None:
    """Encrypt a plaintext MCP server OAuth client secret for at-rest storage.

    Returns a marker-prefixed ciphertext string suitable for a Text column. The
    plaintext is never logged or returned to callers.
    """
    if plaintext is None:
        return None
    if not isinstance(plaintext, str) or not plaintext:
        raise McpCredentialError("MCP server OAuth client secret must be a non-empty string")
    ciphertext = get_encryption_service().encrypt(
        plaintext, associated_data=secret_associated_data("mcp_server", server_id)
    )
    return f"{_ENCRYPTED_MCP_SERVER_SECRET_MARKER}:{ciphertext}"


def decrypt_mcp_server_secret(value: str | None, *, server_id: str) -> str | None:
    """Decrypt a marker-prefixed MCP server OAuth client secret string."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise McpCredentialError("Encrypted MCP server OAuth client secret must be a non-empty string")
    prefix = f"{_ENCRYPTED_MCP_SERVER_SECRET_MARKER}:"
    if not value.startswith(prefix):
        raise McpCredentialError("MCP server OAuth client secret is not encrypted with the expected marker")
    ciphertext = value[len(prefix) :]
    if not ciphertext:
        raise McpCredentialError("Encrypted MCP server OAuth client secret is missing ciphertext")
    return get_encryption_service().decrypt(ciphertext, associated_data=secret_associated_data("mcp_server", server_id))


def validate_mcp_header_map(raw_headers: dict[str, Any], *, field_name: str = "MCP header") -> dict[str, str]:
    headers: dict[str, str] = {}
    seen_names: set[str] = set()
    for key, value in raw_headers.items():
        header = validate_header_name(key, field_name=field_name)
        header_key = header.casefold()
        if header_key in seen_names:
            raise McpCredentialError(f"{field_name} names must be unique")
        seen_names.add(header_key)
        if not isinstance(value, str) or not value:
            raise McpCredentialError(f"{field_name} {header!r} value must be a non-empty string")
        if _HEADER_VALUE_CONTROL_RE.search(value):
            raise McpCredentialError(f"{field_name} {header!r} value must not contain control characters")
        headers[header] = value
    return headers


def encrypt_mcp_credential_payload(payload: dict[str, Any] | None, *, associated_data: bytes) -> dict[str, Any] | None:
    if payload is None:
        return None
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    ciphertext = get_encryption_service().encrypt(plaintext, associated_data=associated_data)
    return {"__type": _ENCRYPTED_MCP_CREDENTIALS_MARKER, "ciphertext": ciphertext}


def decrypt_mcp_credential_payload(payload: dict[str, Any] | None, *, associated_data: bytes) -> dict[str, Any] | None:
    if payload is None:
        return None
    if not _is_encrypted_mcp_payload(payload):
        raise McpCredentialError("MCP credential payload is not encrypted with the expected marker")
    ciphertext = payload.get("ciphertext")
    if not isinstance(ciphertext, str) or not ciphertext:
        raise McpCredentialError("Encrypted MCP credential payload is missing ciphertext")
    parsed = json.loads(get_encryption_service().decrypt(ciphertext, associated_data=associated_data))
    if not isinstance(parsed, dict):
        raise McpCredentialError("Encrypted MCP credential payload must decrypt to an object")
    return parsed


def _validate_credential_metadata(
    *,
    server_id: str,
    credential_scope: CredentialScope,
    user_id: str | None,
    auth_type: AuthType,
    status: McpCredentialStatus,
    background_safe: bool,
    refreshable: bool,
) -> str:
    validated_server_id = validate_uuid_string(server_id, field_name="credential.server_id")
    if not isinstance(credential_scope, str) or credential_scope not in CREDENTIAL_SCOPES:
        raise McpCredentialError(f"Invalid MCP credential_scope: {credential_scope!r}")
    if credential_scope == "tenant" and user_id is not None:
        raise McpCredentialError("Tenant MCP credentials must not include user_id")
    if credential_scope == "user" and (not isinstance(user_id, str) or user_id != user_id.strip() or not user_id):
        raise McpCredentialError("User MCP credentials require a non-empty unpadded user_id")
    if not isinstance(auth_type, str) or auth_type not in AUTH_TYPES:
        raise McpCredentialError(f"Invalid MCP auth_type: {auth_type!r}")
    if not isinstance(status, str) or status not in MCP_CREDENTIAL_STATUSES:
        raise McpCredentialError(f"Invalid MCP credential status: {status!r}")
    if not isinstance(background_safe, bool):
        raise McpCredentialError("MCP background_safe must be a boolean")
    if not isinstance(refreshable, bool):
        raise McpCredentialError("MCP refreshable must be a boolean")
    return validated_server_id


@dataclass(frozen=True)
class McpCredentialRecord:
    id: str
    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    encrypted_payload: dict[str, Any] | None
    status: McpCredentialStatus
    background_safe: bool = False
    refreshable: bool = False
    token_expires_at: datetime | None = None
    oauth_grant_id: str | None = None
    tool_projection_refreshed_at: datetime | None = None
    tool_projection_refresh_after: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_uuid_string(self.id, field_name="credential.id"))
        object.__setattr__(
            self,
            "server_id",
            _validate_credential_metadata(
                server_id=self.server_id,
                credential_scope=self.credential_scope,
                user_id=self.user_id,
                auth_type=self.auth_type,
                status=self.status,
                background_safe=self.background_safe,
                refreshable=self.refreshable,
            ),
        )
        if self.auth_type == "none":
            if self.encrypted_payload is not None:
                raise McpCredentialError("MCP auth_type none must not include payload")
        elif self.encrypted_payload is None:
            raise McpCredentialError(f"MCP auth_type {self.auth_type} requires encrypted_payload")
        if self.token_expires_at is not None and not isinstance(self.token_expires_at, datetime):
            raise McpCredentialError("MCP token_expires_at must be a datetime when provided")
        if self.tool_projection_refreshed_at is not None and not isinstance(
            self.tool_projection_refreshed_at, datetime
        ):
            raise McpCredentialError("MCP tool_projection_refreshed_at must be a datetime when provided")
        if self.tool_projection_refresh_after is not None and not isinstance(
            self.tool_projection_refresh_after, datetime
        ):
            raise McpCredentialError("MCP tool_projection_refresh_after must be a datetime when provided")
        if self.oauth_grant_id is not None:
            object.__setattr__(
                self,
                "oauth_grant_id",
                validate_uuid_string(self.oauth_grant_id, field_name="credential.oauth_grant_id"),
            )
        if self.auth_type != "oauth" and self.oauth_grant_id is not None:
            raise McpCredentialError("Only OAuth credentials may include oauth_grant_id")

    def plaintext_payload(self) -> dict[str, Any] | None:
        return decrypt_mcp_credential_payload(
            self.encrypted_payload,
            associated_data=secret_associated_data(
                "mcp_credential", self.server_id, self.credential_scope, self.user_id, self.auth_type
            ),
        )


@dataclass(frozen=True)
class McpCredentialSummaryRecord:
    """Caller-visible MCP credential metadata with no secret-bearing fields."""

    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    status: McpCredentialStatus
    background_safe: bool
    refreshable: bool

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "server_id",
            _validate_credential_metadata(
                server_id=self.server_id,
                credential_scope=self.credential_scope,
                user_id=self.user_id,
                auth_type=self.auth_type,
                status=self.status,
                background_safe=self.background_safe,
                refreshable=self.refreshable,
            ),
        )


def _headers_from_static_payload(payload: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise McpCredentialError("MCP static_headers credentials require an encrypted payload object")
    extras = sorted(set(payload) - {"headers"})
    if extras:
        raise McpCredentialError(f"MCP static_headers payload has unsupported keys: {extras}")
    raw_headers = payload.get("headers")
    if not isinstance(raw_headers, dict) or not raw_headers:
        raise McpCredentialError("MCP static_headers credentials require a non-empty headers object")
    return validate_mcp_header_map(raw_headers)


def _authorization_header_from_oauth_payload(payload: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise McpCredentialError("MCP oauth credentials require an encrypted payload object")
    try:
        validate_oauth_credential_payload(payload)
    except ValueError as exc:
        raise McpCredentialError(str(exc)) from exc
    access_token = payload["tokens"]["access_token"]
    return {"Authorization": f"Bearer {access_token}"}


def validate_mcp_credential_payload(
    *,
    auth_type: AuthType,
    payload: dict[str, Any] | None,
) -> None:
    if not isinstance(auth_type, str) or auth_type not in AUTH_TYPES:
        raise McpCredentialError(f"Unsupported MCP auth type: {auth_type!r}")

    if auth_type == "none":
        if payload is not None:
            raise McpCredentialError("MCP auth_type none must not include payload")
        return
    if auth_type == "static_headers":
        _headers_from_static_payload(payload)
        return
    if auth_type == "oauth":
        try:
            validate_oauth_credential_payload(payload)
        except ValueError as exc:
            raise McpCredentialError(str(exc)) from exc
        return
    raise McpCredentialError(f"Unsupported MCP auth type: {auth_type}")


def headers_for_credential(
    credential: McpCredentialRecord,
    *,
    credential_scope: CredentialScope,
    supports_async: bool,
    tenant_id: str | None = None,
    tenant_context_header: str | None = None,
    allow_pending_projection: bool = False,
) -> dict[str, str]:
    if not isinstance(credential_scope, str) or credential_scope not in CREDENTIAL_SCOPES:
        raise McpCredentialError(f"Invalid MCP credential_scope: {credential_scope!r}")
    strategy = cast(AuthType, credential.auth_type)
    if not isinstance(strategy, str) or strategy not in AUTH_TYPES:
        raise McpCredentialError(f"Unsupported MCP auth type: {strategy!r}")
    pending_oauth_discovery = (
        allow_pending_projection and credential.status == "pending_projection" and credential.auth_type == "oauth"
    )
    if credential.status != "active" and not pending_oauth_discovery:
        raise McpCredentialError(f"MCP credential is not active: {credential.status}")
    if credential.credential_scope != credential_scope:
        raise McpCredentialError("MCP credential scope mismatch")
    if strategy == "none":
        headers: dict[str, str] = {}
    else:
        user_async_without_background_grant = (
            credential_scope == "user"
            and supports_async
            and not (credential.background_safe and credential.refreshable)
        )
        if user_async_without_background_grant:
            raise McpCredentialError(
                "User-scoped MCP credentials can run asynchronously only when refreshable and background-safe"
            )
        payload = credential.plaintext_payload()
        if strategy == "static_headers":
            headers = _headers_from_static_payload(payload)
        elif strategy == "oauth":
            headers = _authorization_header_from_oauth_payload(payload)
        else:
            raise McpCredentialError(f"Unsupported MCP auth type: {strategy}")

    if tenant_context_header is not None:
        header_name = validate_header_name(tenant_context_header, field_name="tenant_context_header")
        if not tenant_id:
            raise McpCredentialError("tenant_context_header requires tenant_id at runtime")
        if header_name.casefold() in {existing.casefold() for existing in headers}:
            raise McpCredentialError("tenant_context_header must not collide with credential headers")
        headers[header_name] = tenant_id
    return headers
