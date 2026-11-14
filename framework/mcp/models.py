"""Exact MCP runtime contracts used by AgentFlow."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import re
from typing import Any, Iterable, Literal, TypeAlias, cast
from urllib.parse import parse_qsl, urlparse
import uuid

from jsonschema.exceptions import SchemaError
from jsonschema.protocols import Validator
from jsonschema.validators import validator_for
from mcp.shared.auth_utils import resource_url_from_server_url
from referencing import Registry

from framework.knowledge.sources.url_safety import UnsafeUrlError, is_public_ip, parse_http_url

MCP_TOOL_TYPE = "mcp"
MCP_CONFIG_KEY = "mcp"

CredentialScope: TypeAlias = Literal["tenant", "user"]
AuthType: TypeAlias = Literal["none", "static_headers", "oauth"]
CredentialScopePolicy: TypeAlias = Literal["tenant_required", "user_required", "tenant_default_user_override"]
CatalogStatus: TypeAlias = Literal["active", "unavailable", "needs_review"]
McpCredentialStatus: TypeAlias = Literal["active", "disabled", "needs_reauth", "pending_projection"]

CREDENTIAL_SCOPES: frozenset[str] = frozenset(("tenant", "user"))
AUTH_TYPES: frozenset[str] = frozenset(("none", "static_headers", "oauth"))
CREDENTIAL_SCOPE_POLICIES: frozenset[str] = frozenset(
    ("tenant_required", "user_required", "tenant_default_user_override")
)
CATALOG_STATUSES: frozenset[str] = frozenset(("active", "unavailable", "needs_review"))
MCP_CREDENTIAL_STATUSES: frozenset[str] = frozenset(("active", "disabled", "needs_reauth", "pending_projection"))


def credential_scope_for_auth_type(auth_type: AuthType) -> CredentialScope | None:
    """Return the only credential owner allowed by an MCP auth method."""
    if auth_type == "oauth":
        return "user"
    if auth_type == "static_headers":
        return "tenant"
    if auth_type == "none":
        return None
    raise ValueError(f"Unsupported MCP auth_type: {auth_type!r}")


_TOOL_NAME_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,127}$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_ICON_CONTROL_RE = re.compile(r"[\u0000-\u001f\u007f]")
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"(^|[_\-.])("
    r"api[_\-.]?key|app(?:lication)?[_\-.]?key|access[_\-.]?token|refresh[_\-.]?token|auth[_\-.]?token|"
    r"bearer|authorization|password|secret|credential|token|key"
    r")s?($|[_\-.])",
    re.IGNORECASE,
)


def _reject_sensitive_query_params(raw_query: str, *, field_name: str) -> None:
    if not raw_query:
        return
    query_keys = [key for key, _value in parse_qsl(raw_query, keep_blank_values=True)]
    if any(_SENSITIVE_QUERY_PARAM_RE.search(key) for key in query_keys):
        raise ValueError(f"{field_name} query must not include credentials; use MCP credentials instead")


def _require_literal(value: Any, *, field_name: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if value not in allowed:
        allowed_values = ", ".join(sorted(allowed))
        raise ValueError(f"{field_name} must be one of {allowed_values}; got {value!r}")
    return value


def validate_mcp_name_segment(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    if not _TOOL_NAME_SEGMENT_RE.fullmatch(value):
        raise ValueError(
            f"{field_name} must match {_TOOL_NAME_SEGMENT_RE.pattern}. "
            "AgentFlow v1 rejects MCP names that require local alias repair."
        )
    return value


def validate_mcp_display_name(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    if len(value) > 255:
        raise ValueError(f"{field_name} must be 255 characters or fewer")
    return value


def validate_mcp_icon(value: Any, *, field_name: str = "icon") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if value != value.strip():
        raise ValueError(f"{field_name} must be unpadded")
    if not value:
        return None
    if _ICON_CONTROL_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    if "://" in value:
        if len(value) > 2048:
            raise ValueError(f"{field_name} URL must be 2048 characters or fewer")
        try:
            parsed = parse_http_url(value)
        except UnsafeUrlError as exc:
            raise ValueError(f"{field_name} URL is invalid: {exc}") from exc
        if parsed.scheme != "https":
            raise ValueError(f"{field_name} URL must use https")
        host = parsed.hostname or ""
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not is_public_ip(host):
                raise ValueError(f"{field_name} URL host must be public")
        if parsed.fragment:
            raise ValueError(f"{field_name} URL must not include a fragment")
        _reject_sensitive_query_params(parsed.query, field_name=f"{field_name} URL")
        return value
    if len(value) > 16:
        raise ValueError(f"{field_name} inline icon must be 16 characters or fewer")
    return value


def validate_streamable_http_endpoint(endpoint_url: Any) -> str:
    """Validate the single v1 MCP transport URL contract."""
    if not isinstance(endpoint_url, str) or endpoint_url != endpoint_url.strip() or not endpoint_url:
        raise ValueError("endpoint_url must be a non-empty unpadded string")
    parsed = urlparse(endpoint_url)
    if parsed.scheme != "https":
        raise ValueError("endpoint_url must use https")
    try:
        parsed_http = parse_http_url(endpoint_url)
    except UnsafeUrlError as exc:
        raise ValueError(str(exc)) from exc
    if not parsed.netloc:
        raise ValueError("endpoint_url must include a host")
    if not parsed.path or parsed.path == "/":
        raise ValueError("endpoint_url must include the Streamable HTTP path, for example /mcp")
    if parsed.path.rstrip("/").endswith("/sse"):
        raise ValueError("endpoint_url must be a Streamable HTTP endpoint, not an /sse endpoint")
    if parsed.params or parsed.fragment:
        raise ValueError("endpoint_url must not include params or fragment")
    _reject_sensitive_query_params(parsed.query, field_name="endpoint_url")
    host = parsed_http.hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise ValueError("endpoint_url host must be public")
    return endpoint_url


def validate_header_name(value: Any, *, field_name: str = "header") -> str:
    if value is None:
        raise TypeError(f"{field_name} must be a string")
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    if not _HEADER_NAME_RE.fullmatch(value):
        raise ValueError(f"{field_name} is not a valid HTTP header name")
    return value


def validate_uuid_string(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or value != value.strip():
        raise ValueError(f"{field_name} must be a canonical UUID string")
    try:
        parsed = uuid.UUID(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be a UUID string") from exc
    if str(parsed) != value:
        raise ValueError(f"{field_name} must be a canonical UUID string")
    return value


def mcp_schema_validator(schema: dict[str, Any]) -> Validator:
    """Resolve provider schema references only from the supplied schema, never the network."""
    validator_cls = validator_for(schema)
    validator_cls.check_schema(schema)
    return validator_cls(schema, registry=Registry())


def validate_json_schema(schema: Any, *, field_name: str, require_object: bool = False) -> dict[str, Any]:
    if not isinstance(schema, dict):
        raise TypeError(f"{field_name} must be a JSON schema object")
    if require_object and schema.get("type") != "object":
        raise ValueError(f"{field_name}.type must be 'object'")
    properties = schema.get("properties")
    if properties is not None and not isinstance(properties, dict):
        raise TypeError(f"{field_name}.properties must be an object when provided")
    required = schema.get("required")
    if required is not None:
        if not isinstance(required, list) or not all(isinstance(item, str) and item for item in required):
            raise TypeError(f"{field_name}.required must be a list of non-empty strings when provided")
        if len(required) != len(set(required)):
            raise ValueError(f"{field_name}.required entries must be unique")
        if isinstance(properties, dict):
            missing = [item for item in required if item not in properties]
            if missing:
                raise ValueError(f"{field_name}.required contains keys not present in properties: {missing}")
    try:
        validator_for(schema).check_schema(schema)
    except SchemaError as exc:
        raise ValueError(f"{field_name} is not a valid JSON schema: {exc.message}") from exc
    return copy.deepcopy(schema)


def validate_allowed_credential_scopes(value: Any) -> tuple[CredentialScope, ...]:
    if not isinstance(value, list | tuple) or not value:
        raise ValueError("allowed_credential_scopes must be a non-empty list")
    seen: set[str] = set()
    scopes: list[CredentialScope] = []
    for scope in value:
        literal = cast(
            CredentialScope,
            _require_literal(scope, field_name="credential_scope", allowed=CREDENTIAL_SCOPES),
        )
        if literal in seen:
            raise ValueError("allowed_credential_scopes entries must be unique")
        seen.add(literal)
        scopes.append(literal)
    return tuple(scopes)


def validate_credential_scope_allowed(
    *,
    credential_scope: CredentialScope,
    allowed_credential_scopes: tuple[CredentialScope, ...],
    field_name: str = "credential_scope",
) -> None:
    if credential_scope not in allowed_credential_scopes:
        allowed_values = ", ".join(allowed_credential_scopes)
        raise ValueError(f"{field_name} must be allowed by the MCP server; allowed scopes: {allowed_values}")


def required_scopes_for_policy(policy: CredentialScopePolicy) -> tuple[CredentialScope, ...]:
    literal = cast(
        CredentialScopePolicy,
        _require_literal(policy, field_name="credential_scope_policy", allowed=CREDENTIAL_SCOPE_POLICIES),
    )
    if literal == "tenant_required":
        return ("tenant",)
    if literal == "user_required":
        return ("user",)
    return ("tenant", "user")


def validate_credential_scope_policy_allowed(
    *,
    credential_scope_policy: CredentialScopePolicy,
    allowed_credential_scopes: tuple[CredentialScope, ...],
) -> None:
    missing = [
        scope for scope in required_scopes_for_policy(credential_scope_policy) if scope not in allowed_credential_scopes
    ]
    if missing:
        allowed_values = ", ".join(allowed_credential_scopes)
        missing_values = ", ".join(missing)
        raise ValueError(
            f"credential_scope_policy requires unavailable MCP credential scopes: {missing_values}; "
            f"allowed scopes: {allowed_values}"
        )


def tool_digest(
    *,
    remote_tool_name: str,
    description: str | None,
    input_schema: dict[str, Any],
    output_schema: Any,
) -> str:
    payload = {
        "description": description,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "remote_tool_name": remote_tool_name,
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def catalog_digest(tools: list[dict[str, Any]]) -> str:
    encoded = json.dumps(tools, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def build_agentflow_tool_name(*, server_name: str, remote_tool_name: str) -> str:
    clean_server_name = validate_mcp_name_segment(server_name, field_name="server_name")
    clean_remote_name = validate_mcp_name_segment(remote_tool_name, field_name="remote_tool_name")
    name = f"mcp_{clean_server_name}_{clean_remote_name}"
    if len(name) > 255:
        raise ValueError("Imported MCP tool name exceeds 255 characters")
    return name


def validate_https_url(value: Any, *, field_name: str) -> str:
    """Validate an https URL with no embedded credentials, params, or fragment."""
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    if len(value) > 2048:
        raise ValueError(f"{field_name} must be 2048 characters or fewer")
    try:
        parsed = parse_http_url(value)
    except UnsafeUrlError as exc:
        raise ValueError(f"{field_name} is invalid: {exc}") from exc
    if parsed.scheme != "https":
        raise ValueError(f"{field_name} must use https")
    if not parsed.netloc:
        raise ValueError(f"{field_name} must include a host")
    if parsed.fragment:
        raise ValueError(f"{field_name} must not include a fragment")
    host = parsed.hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise ValueError(f"{field_name} host must be public")
    _reject_sensitive_query_params(parsed.query, field_name=field_name)
    return value


def validate_oauth_scopes_string(value: Any, *, field_name: str = "oauth_scopes") -> str:
    """Validate a space-separated OAuth scope string."""
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    if _ICON_CONTROL_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    scopes = value.split(" ")
    if any(not scope for scope in scopes):
        raise ValueError(f"{field_name} must be single-space-separated scope tokens")
    return value


def parse_oauth_expires_at(value: Any, *, field_name: str = "tokens.expires_at") -> datetime:
    """Parse a strict ISO-8601 UTC datetime string into a timezone-aware datetime."""
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty ISO-8601 datetime string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO-8601 datetime string: {exc}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field_name} must include a UTC timezone offset")
    if parsed.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError(f"{field_name} must be expressed in UTC")
    return parsed


def _validate_oauth_tokens(tokens: Any) -> None:
    if not isinstance(tokens, dict):
        raise ValueError("oauth payload tokens must be an object")
    allowed_keys = {"access_token", "refresh_token", "expires_at", "scope", "token_type"}
    extras = sorted(set(tokens) - allowed_keys)
    if extras:
        raise ValueError(f"oauth payload tokens has unsupported keys: {extras}")
    missing = sorted({"access_token", "token_type"} - set(tokens))
    if missing:
        raise ValueError(f"oauth payload tokens is missing required keys: {missing}")

    access_token = tokens["access_token"]
    if not isinstance(access_token, str) or not access_token:
        raise ValueError("oauth payload tokens.access_token must be a non-empty string")

    token_type = tokens["token_type"]
    if token_type != "Bearer":
        raise ValueError("oauth payload tokens.token_type must be exactly 'Bearer'")

    refresh_token = tokens.get("refresh_token")
    if refresh_token is not None and (not isinstance(refresh_token, str) or not refresh_token):
        raise ValueError("oauth payload tokens.refresh_token must be a non-empty string when provided")

    expires_at = tokens.get("expires_at")
    if expires_at is not None:
        parse_oauth_expires_at(expires_at)

    scope = tokens.get("scope")
    if scope is not None and not isinstance(scope, str):
        raise ValueError("oauth payload tokens.scope must be a string when provided")


def _validate_oauth_client_info(client_info: Any) -> None:
    if client_info is None:
        return
    if not isinstance(client_info, dict):
        raise ValueError("oauth payload client_info must be an object when provided")
    # Validate against the pinned MCP SDK contract; reject anything it cannot model.
    from mcp.shared.auth import OAuthClientInformationFull

    try:
        OAuthClientInformationFull.model_validate(client_info)
    except Exception as exc:
        raise ValueError(f"oauth payload client_info is not a valid OAuth client information object: {exc}") from exc


def validate_oauth_credential_payload(payload: Any) -> None:
    """Strict validator for a decrypted MCP OAuth credential payload.

    Rejects unknown keys at every nesting level, applies no coercion, and supplies
    no defaults-on-malformed. The expected shape is::

        {
          "tokens": {"access_token", "refresh_token"?, "expires_at"?, "scope"?, "token_type"},
          "client_info": dict | None,
          "authorization_server": https URL str | None,
          "resource": str | None,
          "token_endpoint": https URL str | None,
          "grant_types_supported": list[str] | None,  # optional legacy capability snapshot
        }

    ``token_endpoint`` is optional and persisted at exchange time so the runtime
    refresh path can POST the refresh grant without re-discovering metadata.
    """
    if not isinstance(payload, dict):
        raise ValueError("oauth payload must be an object")
    allowed_keys = {
        "tokens",
        "client_info",
        "authorization_server",
        "resource",
        "token_endpoint",
        "grant_types_supported",
    }
    extras = sorted(set(payload) - allowed_keys)
    if extras:
        raise ValueError(f"oauth payload has unsupported keys: {extras}")
    if "tokens" not in payload:
        raise ValueError("oauth payload is missing required key: tokens")

    _validate_oauth_tokens(payload["tokens"])
    _validate_oauth_client_info(payload.get("client_info"))
    grants = payload.get("grant_types_supported")
    if grants is not None and (
        not isinstance(grants, list) or any(not isinstance(value, str) or not value for value in grants)
    ):
        raise ValueError("oauth payload grant_types_supported must be a list of non-empty strings or null")

    authorization_server = payload.get("authorization_server")
    if authorization_server is not None:
        validate_https_url(authorization_server, field_name="oauth payload authorization_server")

    resource = payload.get("resource")
    if resource is not None and not isinstance(resource, str):
        raise ValueError("oauth payload resource must be a string when provided")

    token_endpoint = payload.get("token_endpoint")
    if token_endpoint is not None:
        validate_https_url(token_endpoint, field_name="oauth payload token_endpoint")


@dataclass(frozen=True)
class McpServerOauthConfig:
    """Validated, non-secret view of a server's OAuth client configuration.

    The client secret is handled in ciphertext by the service layer and is never
    carried here.
    """

    issuer: str
    client_id: str
    scopes: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "issuer", validate_https_url(self.issuer, field_name="oauth_issuer"))
        if not isinstance(self.client_id, str) or self.client_id != self.client_id.strip() or not self.client_id:
            raise ValueError("oauth_client_id must be a non-empty unpadded string")
        if self.scopes is not None:
            object.__setattr__(self, "scopes", validate_oauth_scopes_string(self.scopes))


@dataclass(frozen=True)
class McpServerRecord:
    id: str
    name: str
    display_name: str
    description: str | None
    endpoint_url: str
    available: bool
    allowed_credential_scopes: tuple[CredentialScope, ...]
    default_credential_scope: CredentialScope
    auth_type: AuthType = "none"
    tenant_context_header: str | None = None
    icon: str | None = None
    oauth_issuer: str | None = None
    oauth_client_id: str | None = None
    oauth_scopes: str | None = None
    oauth_resource: str | None = None
    has_oauth_client_secret: bool = False
    last_catalog: dict[str, Any] | None = None
    catalog_digest: str | None = None
    last_discovered_at: Any | None = None
    discovery_configuration_fingerprint: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", validate_uuid_string(self.id, field_name="server.id"))
        object.__setattr__(self, "name", validate_mcp_name_segment(self.name, field_name="server.name"))
        object.__setattr__(
            self,
            "display_name",
            validate_mcp_display_name(self.display_name, field_name="server.display_name"),
        )
        object.__setattr__(self, "icon", validate_mcp_icon(self.icon, field_name="server.icon"))
        object.__setattr__(self, "endpoint_url", validate_streamable_http_endpoint(self.endpoint_url))
        if not isinstance(self.available, bool):
            raise ValueError("server.available must be a boolean")
        auth_type = cast(
            AuthType,
            _require_literal(self.auth_type, field_name="server.auth_type", allowed=AUTH_TYPES),
        )
        object.__setattr__(self, "auth_type", auth_type)
        scopes = validate_allowed_credential_scopes(list(self.allowed_credential_scopes))
        object.__setattr__(self, "allowed_credential_scopes", scopes)
        default_scope = cast(
            CredentialScope,
            _require_literal(
                self.default_credential_scope,
                field_name="server.default_credential_scope",
                allowed=CREDENTIAL_SCOPES,
            ),
        )
        if default_scope not in scopes:
            raise ValueError("default_credential_scope must be included in allowed_credential_scopes")
        object.__setattr__(self, "default_credential_scope", default_scope)
        if self.tenant_context_header is not None:
            object.__setattr__(
                self,
                "tenant_context_header",
                validate_header_name(self.tenant_context_header, field_name="tenant_context_header"),
            )
        if self.oauth_issuer is not None:
            object.__setattr__(
                self,
                "oauth_issuer",
                validate_https_url(self.oauth_issuer, field_name="server.oauth_issuer"),
            )
        if self.oauth_client_id is not None and (
            not isinstance(self.oauth_client_id, str)
            or self.oauth_client_id != self.oauth_client_id.strip()
            or not self.oauth_client_id
        ):
            raise ValueError("server.oauth_client_id must be a non-empty unpadded string")
        if self.oauth_scopes is not None:
            object.__setattr__(
                self,
                "oauth_scopes",
                validate_oauth_scopes_string(self.oauth_scopes, field_name="server.oauth_scopes"),
            )
        if self.oauth_resource is not None:
            if auth_type != "oauth":
                raise ValueError("server.oauth_resource requires auth_type='oauth'")
            object.__setattr__(
                self,
                "oauth_resource",
                validate_https_url(self.oauth_resource, field_name="server.oauth_resource"),
            )
        if (self.oauth_issuer is None) != (self.oauth_client_id is None):
            raise ValueError("server.oauth_issuer and server.oauth_client_id must be configured together")
        if auth_type != "oauth" and any(
            value is not None for value in (self.oauth_issuer, self.oauth_client_id, self.oauth_scopes)
        ):
            raise ValueError("server OAuth client configuration requires auth_type='oauth'")
        if self.oauth_scopes is not None and self.oauth_issuer is None:
            raise ValueError("server.oauth_scopes requires server.oauth_issuer and server.oauth_client_id")
        if not isinstance(self.has_oauth_client_secret, bool):
            raise ValueError("server.has_oauth_client_secret must be a boolean")
        if self.has_oauth_client_secret and self.oauth_issuer is None:
            raise ValueError("server.has_oauth_client_secret requires OAuth issuer/client configuration")

    @property
    def oauth_resource_indicator(self) -> str:
        return self.oauth_resource or resource_url_from_server_url(self.endpoint_url)


@dataclass(frozen=True)
class McpServerSummaryRecord(McpServerRecord):
    """Management metadata; cached tool schemas are not loaded."""

    catalog_tool_count: int | None = None


@dataclass(frozen=True)
class McpToolConfiguration:
    server_id: str
    remote_tool_name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    tool_digest: str
    credential_scope_policy: CredentialScopePolicy
    catalog_status: CatalogStatus

    def __post_init__(self) -> None:
        object.__setattr__(self, "server_id", validate_uuid_string(self.server_id, field_name="mcp.server_id"))
        object.__setattr__(
            self,
            "remote_tool_name",
            validate_mcp_name_segment(self.remote_tool_name, field_name="mcp.remote_tool_name"),
        )
        object.__setattr__(
            self,
            "input_schema",
            validate_json_schema(self.input_schema, field_name="mcp.input_schema", require_object=True),
        )
        if self.output_schema is not None:
            object.__setattr__(
                self,
                "output_schema",
                validate_json_schema(self.output_schema, field_name="mcp.output_schema"),
            )
        if not isinstance(self.tool_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", self.tool_digest):
            raise ValueError("mcp.tool_digest must be a lowercase SHA-256 hex digest")
        object.__setattr__(
            self,
            "credential_scope_policy",
            cast(
                CredentialScopePolicy,
                _require_literal(
                    self.credential_scope_policy,
                    field_name="mcp.credential_scope_policy",
                    allowed=CREDENTIAL_SCOPE_POLICIES,
                ),
            ),
        )
        object.__setattr__(
            self,
            "catalog_status",
            cast(
                CatalogStatus,
                _require_literal(self.catalog_status, field_name="mcp.catalog_status", allowed=CATALOG_STATUSES),
            ),
        )


@dataclass(frozen=True)
class ImportedMcpTool:
    """Strictly decoded imported-tool row plus its untouched outer configuration."""

    tool: Any
    configuration: dict[str, Any]
    mcp: McpToolConfiguration

    def configuration_with_catalog_metadata(
        self,
        catalog_status: CatalogStatus,
        *,
        title: str | None = None,
        discovered_schema: McpToolConfiguration | None = None,
    ) -> dict[str, Any]:
        next_status = cast(
            CatalogStatus,
            _require_literal(catalog_status, field_name="mcp.catalog_status", allowed=CATALOG_STATUSES),
        )
        updated_mcp_configuration = dict(self.configuration[MCP_CONFIG_KEY])
        if discovered_schema is not None:
            updated_mcp_configuration.update(
                input_schema=discovered_schema.input_schema,
                output_schema=discovered_schema.output_schema,
                tool_digest=discovered_schema.tool_digest,
            )
        updated_mcp_configuration["catalog_status"] = next_status
        updated_configuration = dict(self.configuration)
        updated_configuration[MCP_CONFIG_KEY] = updated_mcp_configuration
        if title and updated_configuration.get("display_name") in (None, ""):
            updated_configuration["display_name"] = title
        return updated_configuration


def parse_mcp_tool_configuration(configuration: Any) -> McpToolConfiguration:
    if not isinstance(configuration, dict):
        raise TypeError("Tool configuration must be an object")
    raw = configuration.get(MCP_CONFIG_KEY)
    if not isinstance(raw, dict):
        raise ValueError("MCP tools require configuration.mcp")
    allowed_keys = {
        "catalog_status",
        "credential_scope_policy",
        "input_schema",
        "output_schema",
        "remote_tool_name",
        "server_id",
        "tool_digest",
    }
    extras = sorted(set(raw) - allowed_keys)
    if extras:
        raise ValueError(f"Unsupported configuration.mcp keys: {extras}")
    missing = sorted(allowed_keys - {"output_schema"} - set(raw))
    if missing:
        raise ValueError(f"Missing configuration.mcp keys: {missing}")
    return McpToolConfiguration(
        server_id=raw["server_id"],
        remote_tool_name=raw["remote_tool_name"],
        input_schema=raw["input_schema"],
        output_schema=raw.get("output_schema"),
        tool_digest=raw["tool_digest"],
        credential_scope_policy=raw["credential_scope_policy"],
        catalog_status=raw["catalog_status"],
    )


def index_imported_mcp_tools(tools: Iterable[Any]) -> dict[str, ImportedMcpTool]:
    """Decode imported tool rows once and index them by exact remote tool name."""
    indexed: dict[str, ImportedMcpTool] = {}
    for tool in tools:
        tool_id = str(getattr(tool, "id", "<unknown>"))
        configuration = getattr(tool, "configuration", None)
        try:
            mcp_configuration = parse_mcp_tool_configuration(configuration)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Imported MCP tool '{tool_id}' has invalid configuration: {exc}") from exc
        assert isinstance(configuration, dict)
        if mcp_configuration.remote_tool_name in indexed:
            raise ValueError(f"Imported MCP tools contain duplicate remote name '{mcp_configuration.remote_tool_name}'")
        indexed[mcp_configuration.remote_tool_name] = ImportedMcpTool(
            tool=tool,
            configuration=configuration,
            mcp=mcp_configuration,
        )
    return indexed
