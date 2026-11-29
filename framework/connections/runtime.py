"""``runtime.connections``: the only way a code-defined tool reaches a connected account.

``bind_tool_connections`` runs before the tool body. It resolves the invoking member's default account for each
of the tool's ``requires=`` entries in one query and fails the call with ``ConnectionRequiredError`` when any is
unmet. The bound ``ToolConnections`` serves only the providers the tool declared:

* ``client(provider)`` is an HTTP client that injects and refreshes the account's token, sends requests only to
  the provider manifest's ``api_base_urls`` over public addresses, never follows redirects, and redacts errors.
* ``auth(provider)`` returns the account's current access token for a first-party tool that must hand it to a
  vendor SDK; host and address restrictions do not apply on that path, and each issue is logged.

The bound object is rebuilt from the call's principal for every execution (including queued tools and sub-agent
workers) and is never serialized.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from framework.connections.manifest import ConnectionProviderSpec, url_is_under_base
from framework.connections.oauth_broker import (
    ConnectionReauthRequiredError,
    ConnectionRefreshError,
    fresh_connection_secret,
)
from framework.connections.requirements import Connection, ConnectionRequiredError, MissingConnection
from framework.connections.store import ConnectionRecord, OAuthTokenSecret, default_user_connections
from framework.database.connection import get_current_tenant, get_database
from framework.exceptions import ToolError
from framework.integrations.manifests import IntegrationManifest, get_connection_provider
from framework.logging.enhanced_logger import get_logger
from framework.oauth.protocol import OAUTH_HTTP_TIMEOUT_SECONDS
from framework.security.public_http import public_http_transport
from framework.security.redaction import redact_text

if TYPE_CHECKING:
    from framework.tools.runtime_context import ToolRuntimeContext

logger = get_logger()

CONNECTION_EGRESS_DENIED_ERROR_TYPE = "CONNECTION_EGRESS_DENIED"


def connection_http_transport() -> httpx.AsyncBaseTransport:
    """The transport connection clients send through: public addresses only, vetted at the socket."""
    return public_http_transport()


@dataclass(slots=True)
class _Binding:
    requirement: Connection
    manifest: IntegrationManifest
    spec: ConnectionProviderSpec
    record: ConnectionRecord


@dataclass(frozen=True, slots=True)
class ConnectionAuth:
    """A connected account's current credential, for a vendor SDK."""

    provider_id: str
    connection_id: str
    account_label: str
    access_token: str = field(repr=False)
    scopes: tuple[str, ...]


class ConnectionHttpClient:
    """HTTP client for one connected account, restricted to its provider's API base URLs."""

    def __init__(self, *, tool_name: str, binding: _Binding, http: httpx.AsyncClient) -> None:
        self._tool_name = tool_name
        self._binding = binding
        self._http = http

    @property
    def account_label(self) -> str:
        return self._binding.record.label

    def _resolve_url(self, url: str) -> str:
        base_urls = self._binding.spec.api_base_urls
        if not isinstance(url, str) or not url:
            raise ValueError("Connection request URL must be a non-empty string")
        resolved = url if urlsplit(url).scheme else f"{base_urls[0]}/{url.lstrip('/')}"
        if not url_is_under_base(resolved, base_urls):
            raise ToolError(
                f"{self._tool_name} may only call {self._binding.manifest.display_name}'s API "
                f"({', '.join(base_urls)}).",
                tool_name=self._tool_name,
                details={"provider_id": self._binding.record.provider_id, "url": redact_text(resolved)},
                is_retryable=False,
                error_type=CONNECTION_EGRESS_DENIED_ERROR_TYPE,
            )
        return resolved

    async def _send(self, method: str, url: str, *, secret: OAuthTokenSecret, kwargs: dict[str, Any]) -> httpx.Response:
        headers = dict(kwargs.pop("headers", None) or {})
        if any(name.lower() == "authorization" for name in headers):
            raise ValueError("Connection requests must not set Authorization; the connection supplies it")
        headers["Authorization"] = f"Bearer {secret.access_token}"
        try:
            return await self._http.request(method, url, headers=headers, follow_redirects=False, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolError(
                redact_text(f"{self._binding.manifest.display_name} request failed: {exc}"),
                tool_name=self._tool_name,
                details={"provider_id": self._binding.record.provider_id},
                is_retryable=True,
                error_type="CONNECTION_REQUEST_FAILED",
            ) from exc

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request with the account's token; a relative ``url`` resolves against the first API base URL.

        A 401 refreshes the token once and retries. Redirect responses are returned as-is, never followed.
        """
        if "follow_redirects" in kwargs or "auth" in kwargs:
            raise ValueError("Connection requests manage redirects and authentication themselves")
        resolved = self._resolve_url(url)
        secret = await self._secret(force=False)
        retry_kwargs = dict(kwargs)
        response = await self._send(method, resolved, secret=secret, kwargs=kwargs)
        if response.status_code != 401 or not self._binding.record.offline:
            return response
        await response.aclose()
        secret = await self._secret(force=True)
        return await self._send(method, resolved, secret=secret, kwargs=retry_kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def _secret(self, *, force: bool) -> OAuthTokenSecret:
        return await _fresh_secret(self._tool_name, self._binding, force=force)


async def _fresh_secret(tool_name: str, binding: _Binding, *, force: bool) -> OAuthTokenSecret:
    try:
        record, secret = await fresh_connection_secret(binding.record, force=force)
    except ConnectionReauthRequiredError as exc:
        raise ConnectionRequiredError(
            tool_name=tool_name,
            missing=(_missing(binding.requirement, binding.manifest, reason="needs_reauth", record=exc.record),),
        ) from exc
    except ConnectionRefreshError as exc:
        raise ToolError(
            redact_text(f"{binding.manifest.display_name} could not refresh its access: {exc}"),
            tool_name=tool_name,
            details={"provider_id": binding.record.provider_id},
            is_retryable=True,
            error_type="CONNECTION_REFRESH_FAILED",
        ) from exc
    binding.record = record
    return secret


class ToolConnections:
    """The connections one tool call may use: exactly the providers its ``requires=`` declares."""

    def __init__(self, *, tool_name: str, bindings: Mapping[str, _Binding]) -> None:
        self._tool_name = tool_name
        self._bindings = dict(bindings)
        self._http: httpx.AsyncClient | None = None

    def _binding(self, provider: str) -> _Binding:
        binding = self._bindings.get(provider)
        if binding is None:
            declared = ", ".join(sorted(self._bindings)) or "none"
            raise ToolError(
                f"{self._tool_name} did not declare a connection to {provider!r} (declared: {declared}).",
                tool_name=self._tool_name,
                details={"provider_id": provider},
                is_retryable=False,
                error_type=CONNECTION_EGRESS_DENIED_ERROR_TYPE,
            )
        return binding

    def client(self, provider: str) -> ConnectionHttpClient:
        binding = self._binding(provider)
        if self._http is None:
            self._http = httpx.AsyncClient(
                transport=connection_http_transport(),
                timeout=httpx.Timeout(OAUTH_HTTP_TIMEOUT_SECONDS),
                follow_redirects=False,
                trust_env=False,
            )
        return ConnectionHttpClient(tool_name=self._tool_name, binding=binding, http=self._http)

    async def auth(self, provider: str) -> ConnectionAuth:
        binding = self._binding(provider)
        secret = await _fresh_secret(self._tool_name, binding, force=False)
        logger.info(
            "Issued a connection credential to a tool",
            event="connections.sdk_credentials_issued",
            data={
                "tool_name": self._tool_name,
                "provider_id": binding.record.provider_id,
                "connection_id": binding.record.id,
            },
        )
        return ConnectionAuth(
            provider_id=binding.record.provider_id,
            connection_id=binding.record.id,
            account_label=binding.record.label,
            access_token=secret.access_token,
            scopes=binding.record.granted_scopes,
        )

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None


def _missing(
    requirement: Connection,
    manifest: IntegrationManifest,
    *,
    reason: Any,
    record: ConnectionRecord | None,
) -> MissingConnection:
    return MissingConnection(
        provider_id=requirement.provider,
        provider_display_name=manifest.display_name,
        owner=requirement.owner,
        capabilities=requirement.capabilities,
        reason=reason,
        connection_id=record.id if record is not None else None,
        account_label=record.label if record is not None else None,
    )


async def bind_tool_connections(
    *, tool_name: str, requirements: tuple[Connection, ...], runtime: ToolRuntimeContext
) -> ToolConnections:
    """Resolve the invoking member's default account for each requirement, or raise ``ConnectionRequiredError``."""
    if not requirements:
        raise ValueError("bind_tool_connections requires at least one requirement")
    tenant = get_current_tenant()
    if not tenant or (runtime.identity.tenant_id is not None and runtime.identity.tenant_id != tenant):
        raise ToolError(
            f"{tool_name} cannot resolve connections outside its tenant.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="MISSING_CONTEXT",
        )
    manifests = {requirement.provider: get_connection_provider(requirement.provider) for requirement in requirements}
    owner_user_id = runtime.identity.account_user_id
    if owner_user_id is None:
        raise ConnectionRequiredError(
            tool_name=tool_name,
            missing=tuple(
                _missing(requirement, manifests[requirement.provider], reason="no_personal_account", record=None)
                for requirement in requirements
            ),
        )
    async with (await get_database()).async_session_factory() as session:
        records = await default_user_connections(
            session,
            owner_user_id=owner_user_id,
            provider_ids=tuple(requirement.provider for requirement in requirements),
        )
    missing: list[MissingConnection] = []
    bindings: dict[str, _Binding] = {}
    for requirement in requirements:
        manifest = manifests[requirement.provider]
        record = records.get(requirement.provider)
        if record is None or record.status == "revoked":
            missing.append(_missing(requirement, manifest, reason="not_connected", record=record))
        elif record.status == "needs_reauth":
            missing.append(_missing(requirement, manifest, reason="needs_reauth", record=record))
        elif record.status == "disabled":
            missing.append(_missing(requirement, manifest, reason="disabled", record=record))
        elif not set(requirement.capabilities) <= set(record.granted_capabilities):
            missing.append(_missing(requirement, manifest, reason="missing_capabilities", record=record))
        else:
            spec = manifest.connection
            if spec is None:
                raise ValueError(f"Provider {requirement.provider!r} has no connection section")
            bindings[requirement.provider] = _Binding(
                requirement=requirement, manifest=manifest, spec=spec, record=record
            )
    if missing:
        raise ConnectionRequiredError(tool_name=tool_name, missing=tuple(missing))
    return ToolConnections(tool_name=tool_name, bindings=bindings)


__all__ = [
    "CONNECTION_EGRESS_DENIED_ERROR_TYPE",
    "ConnectionAuth",
    "ConnectionHttpClient",
    "ToolConnections",
    "bind_tool_connections",
    "connection_http_transport",
]
