"""Curated MCP quick-install catalog.

This module is intentionally separate from tenant-installed ``mcp_servers``.
Entries here describe provider compatibility with AgentFlow's current MCP
runtime contract; tenant-specific server rows remain owned by ``McpService``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, ValuesView
from dataclasses import dataclass
from functools import cache
from pathlib import Path
import re
from typing import Any, Literal, TypeAlias, cast

import yaml

from framework.mcp.models import (
    AuthType,
    CredentialScope,
    credential_scope_for_auth_type,
    validate_allowed_credential_scopes,
    validate_https_url,
    validate_mcp_display_name,
    validate_mcp_icon,
    validate_mcp_name_segment,
    validate_oauth_scopes_string,
    validate_streamable_http_endpoint,
)

McpCatalogStatus: TypeAlias = Literal["supported", "beta", "blocked", "unsupported"]
McpCatalogTransport: TypeAlias = Literal["streamable_http", "sse", "stdio", "local", "proxy", "unknown"]
McpCatalogNextAction: TypeAlias = Literal["oauth", "static_headers", "discover", "blocked", "unsupported"]
McpCatalogRiskTier: TypeAlias = Literal["low", "medium", "high"]

_CATALOG_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_CATALOG_STATUSES: frozenset[str] = frozenset(("supported", "beta", "blocked", "unsupported"))
_TRANSPORTS: frozenset[str] = frozenset(("streamable_http", "sse", "stdio", "local", "proxy", "unknown"))
_NEXT_ACTIONS: frozenset[str] = frozenset(("oauth", "static_headers", "discover", "blocked", "unsupported"))
_RISK_TIERS: frozenset[str] = frozenset(("low", "medium", "high"))


def _validate_catalog_id(value: str) -> str:
    if not isinstance(value, str) or not _CATALOG_ID_RE.fullmatch(value):
        raise ValueError("MCP catalog id must be a lowercase snake_case identifier")
    return value


def _validate_non_empty_text(field_name: str, value: object) -> str:
    if not isinstance(value, str) or value != value.strip() or not value:
        raise ValueError(f"{field_name} must be a non-empty unpadded string")
    return value


def _validate_optional_endpoint(status: McpCatalogStatus, endpoint_url: str | None) -> str | None:
    if endpoint_url is None:
        if status in ("supported", "beta"):
            raise ValueError("Installable MCP catalog entries require endpoint_url")
        return None
    return validate_streamable_http_endpoint(endpoint_url)


def _validate_url_tuple(field_name: str, values: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(values, tuple) or not values:
        raise ValueError(f"{field_name} must be a non-empty tuple")
    return tuple(validate_https_url(value, field_name=field_name) for value in values)


@dataclass(frozen=True)
class McpCatalogManifest:
    """Static provider compatibility record for the MCP quick-install catalog."""

    catalog_id: str
    display_name: str
    category: str
    description: str
    status: McpCatalogStatus
    status_reason: str
    source_urls: tuple[str, ...]
    transport: McpCatalogTransport
    auth_type: AuthType | None
    endpoint_url: str | None
    server_name: str | None
    icon: str | None
    allowed_credential_scopes: tuple[CredentialScope, ...] = ("tenant", "user")
    default_credential_scope: CredentialScope = "tenant"
    oauth_issuer: str | None = None
    oauth_scopes: str | None = None
    tenant_context_header: str | None = None
    risk_tier: McpCatalogRiskTier = "medium"
    read_write_notes: str = ""
    supports_secretless_discovery: bool = False
    supports_secretless_oauth_metadata: bool = False
    validation_notes: str = ""

    def __post_init__(self) -> None:
        status = self.status
        if status not in _CATALOG_STATUSES:
            raise ValueError(f"Unsupported MCP catalog status {status!r}")
        if self.transport not in _TRANSPORTS:
            raise ValueError(f"Unsupported MCP catalog transport {self.transport!r}")
        if self.risk_tier not in _RISK_TIERS:
            raise ValueError(f"Unsupported MCP catalog risk tier {self.risk_tier!r}")
        object.__setattr__(self, "catalog_id", _validate_catalog_id(self.catalog_id))
        object.__setattr__(
            self, "display_name", validate_mcp_display_name(self.display_name, field_name="display_name")
        )
        object.__setattr__(self, "category", _validate_non_empty_text("category", self.category))
        object.__setattr__(self, "description", _validate_non_empty_text("description", self.description))
        object.__setattr__(self, "status_reason", _validate_non_empty_text("status_reason", self.status_reason))
        object.__setattr__(self, "source_urls", _validate_url_tuple("source_urls", self.source_urls))
        object.__setattr__(self, "endpoint_url", _validate_optional_endpoint(status, self.endpoint_url))
        if self.server_name is not None:
            object.__setattr__(
                self, "server_name", validate_mcp_name_segment(self.server_name, field_name="server_name")
            )
        elif status in ("supported", "beta"):
            raise ValueError("Installable MCP catalog entries require server_name")
        object.__setattr__(self, "icon", validate_mcp_icon(self.icon, field_name="icon"))
        if self.auth_type is not None and self.auth_type not in ("none", "static_headers", "oauth"):
            raise ValueError("auth_type is not supported by AgentFlow's MCP runtime")
        if status in ("supported", "beta") and self.auth_type is None:
            raise ValueError("Installable MCP catalog entries require auth_type")
        scopes = validate_allowed_credential_scopes(self.allowed_credential_scopes)
        required_scope = credential_scope_for_auth_type(self.auth_type) if self.auth_type is not None else None
        if self.auth_type is not None:
            resolved_scope = required_scope or "tenant"
            scopes = (resolved_scope,)
            object.__setattr__(self, "default_credential_scope", resolved_scope)
        object.__setattr__(self, "allowed_credential_scopes", scopes)
        if self.default_credential_scope not in scopes:
            raise ValueError("default_credential_scope must be allowed by the catalog entry")
        if self.oauth_issuer is not None:
            object.__setattr__(self, "oauth_issuer", validate_https_url(self.oauth_issuer, field_name="oauth_issuer"))
        if self.oauth_scopes is not None:
            object.__setattr__(self, "oauth_scopes", validate_oauth_scopes_string(self.oauth_scopes))
        if self.auth_type == "oauth" and self.status in ("supported", "beta"):
            # ``oauth_issuer`` may be omitted for providers that advertise RFC 9728
            # protected-resource metadata from the MCP endpoint.
            pass
        if self.auth_type != "oauth" and self.oauth_issuer is not None:
            raise ValueError("oauth_issuer requires auth_type='oauth'")
        if not isinstance(self.supports_secretless_discovery, bool):
            raise ValueError("supports_secretless_discovery must be a boolean")
        if not isinstance(self.supports_secretless_oauth_metadata, bool):
            raise ValueError("supports_secretless_oauth_metadata must be a boolean")
        object.__setattr__(
            self, "read_write_notes", _validate_non_empty_text("read_write_notes", self.read_write_notes)
        )
        object.__setattr__(
            self,
            "validation_notes",
            _validate_non_empty_text("validation_notes", self.validation_notes),
        )

    @property
    def installable(self) -> bool:
        return self.status in ("supported", "beta")

    @property
    def next_action(self) -> McpCatalogNextAction:
        if self.status == "blocked":
            return "blocked"
        if self.status == "unsupported":
            return "unsupported"
        if self.auth_type == "oauth":
            return "oauth"
        if self.auth_type == "static_headers":
            return "static_headers"
        return "discover"


_MANIFESTS_DIR = Path(__file__).with_name("catalog_manifests")
_REQUIRED_MANIFEST_FIELDS: frozenset[str] = frozenset(
    {
        "catalog_id",
        "display_name",
        "category",
        "description",
        "status",
        "status_reason",
        "source_urls",
        "transport",
        "auth_type",
        "endpoint_url",
        "server_name",
        "icon",
        "risk_tier",
        "read_write_notes",
        "validation_notes",
    }
)
_OPTIONAL_MANIFEST_FIELDS: frozenset[str] = frozenset(
    {
        "allowed_credential_scopes",
        "default_credential_scope",
        "oauth_issuer",
        "oauth_scopes",
        "tenant_context_header",
        "supports_secretless_discovery",
        "supports_secretless_oauth_metadata",
    }
)


def _validate_manifest_payload(path: Path, payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"MCP catalog manifest {path.name} must contain a YAML mapping")

    manifest = cast(dict[str, Any], payload)
    unknown_fields = set(manifest) - _REQUIRED_MANIFEST_FIELDS - _OPTIONAL_MANIFEST_FIELDS
    if unknown_fields:
        raise ValueError(f"MCP catalog manifest {path.name} contains unknown fields: {sorted(unknown_fields)}")

    missing_fields = _REQUIRED_MANIFEST_FIELDS - set(manifest)
    if missing_fields:
        raise ValueError(f"MCP catalog manifest {path.name} is missing fields: {sorted(missing_fields)}")

    catalog_id = manifest["catalog_id"]
    if not isinstance(catalog_id, str) or path.stem != catalog_id:
        raise ValueError(f"MCP catalog manifest {path.name} must use catalog_id matching its filename")

    for tuple_field in ("source_urls", "allowed_credential_scopes"):
        if tuple_field in manifest and manifest[tuple_field] is not None:
            value = manifest[tuple_field]
            if not isinstance(value, list):
                raise ValueError(f"MCP catalog manifest {path.name} field {tuple_field} must be a YAML list")
            manifest[tuple_field] = tuple(value)

    return manifest


def _load_mcp_catalog_manifests() -> dict[str, McpCatalogManifest]:
    manifests: dict[str, McpCatalogManifest] = {}
    for path in sorted(_MANIFESTS_DIR.glob("*.yaml")):
        payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        manifest_payload = _validate_manifest_payload(path, payload)
        manifest = McpCatalogManifest(**manifest_payload)
        if manifest.catalog_id in manifests:
            raise ValueError(f"Duplicate MCP catalog id {manifest.catalog_id!r}")
        manifests[manifest.catalog_id] = manifest

    if not manifests:
        raise ValueError("MCP catalog must include at least one manifest")

    return manifests


@cache
def _get_mcp_catalog_manifests() -> Mapping[str, McpCatalogManifest]:
    return _load_mcp_catalog_manifests()


class _LazyMcpCatalogManifestMapping(Mapping[str, McpCatalogManifest]):
    """Read-only catalog mapping that loads manifest files only when used."""

    def __getitem__(self, catalog_id: str) -> McpCatalogManifest:
        return _get_mcp_catalog_manifests()[catalog_id]

    def __iter__(self) -> Iterator[str]:
        return iter(_get_mcp_catalog_manifests())

    def __len__(self) -> int:
        return len(_get_mcp_catalog_manifests())

    def get(self, catalog_id: str, default: McpCatalogManifest | None = None) -> McpCatalogManifest | None:
        return _get_mcp_catalog_manifests().get(catalog_id, default)

    def values(self) -> ValuesView[McpCatalogManifest]:
        return _get_mcp_catalog_manifests().values()


MCP_CATALOG_MANIFESTS: Mapping[str, McpCatalogManifest] = _LazyMcpCatalogManifestMapping()


def list_mcp_catalog_manifests() -> list[McpCatalogManifest]:
    """Return catalog manifests sorted by provider id for stable API output."""
    manifests = _get_mcp_catalog_manifests()
    return [manifests[catalog_id] for catalog_id in sorted(manifests)]


def get_mcp_catalog_manifest(catalog_id: str) -> McpCatalogManifest | None:
    return _get_mcp_catalog_manifests().get(catalog_id)
