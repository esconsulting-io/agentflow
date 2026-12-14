"""``runtime.connections``: the only way a code-defined tool reaches a connected account.

``bind_tool_connections`` runs before the tool body. It resolves the invoking member's default account for each
of the tool's ``requires=`` entries in one query and fails the call with ``ConnectionRequiredError`` when any is
unmet. The bound ``ToolConnections`` serves only the providers the tool declared:

* ``client(provider)`` is an HTTP client that injects and refreshes the account's token, sends requests only to
  the provider manifest's ``api_base_urls`` over public addresses, never follows redirects, retries rate-limited
  responses within the manifest's policy, and redacts errors.
* ``auth(provider)`` returns the account's current access token for a first-party tool that must hand it to a
  vendor SDK; host and address restrictions do not apply on that path, and each issue is logged.
* ``api_key(provider)`` and ``selected_api_key(capability)`` return the workspace key of a ``owner="workspace"``
  requirement, for a first-party tool that sends it itself; each issue is logged.

The bound object is rebuilt from the call's principal for every execution (including queued tools and sub-agent
workers) and is never serialized.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import httpx

from framework.connections.availability import unmet_reason
from framework.connections.oauth_broker import (
    ConnectionReauthRequiredError,
    ConnectionRefreshError,
    fresh_connection_secret,
)
from framework.connections.requirements import Connection, ConnectionRequiredError, MissingConnection
from framework.connections.store import ConnectionRecord, OAuthTokenSecret, default_user_connections
from framework.connections.workspace_keys import (
    WorkspaceApiKey,
    WorkspaceApiKeyUnavailable,
    resolve_workspace_api_keys,
)
from framework.database.connection import get_current_tenant, get_database
from framework.exceptions import ToolError
from framework.integrations.tenant_web_search import get_tenant_web_search_provider
from framework.integrations.web_search import WebSearchProviderUnresolved, resolve_web_search_provider
from framework.logging.enhanced_logger import get_logger
from framework.oauth.protocol import OAUTH_HTTP_TIMEOUT_SECONDS
from framework.provider_catalog.connections import ConnectionProviderSpec, ConnectionRateLimitPolicy, url_is_under_base
from framework.provider_catalog.integrations import (
    CONNECTION_PROVIDERS,
    IntegrationManifest,
    connection_provider_display_name,
    integration_error_details,
)
from framework.security.public_http import public_http_transport
from framework.security.redaction import redact_text
from framework.utils.datetime_utils import utc_now_aware
from framework.utils.db_session import session_scope
from framework.utils.http_client import create_http_client
from framework.utils.http_headers import parse_retry_after

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


logger = get_logger()

CONNECTION_EGRESS_DENIED_ERROR_TYPE = "CONNECTION_EGRESS_DENIED"
CONNECTION_RATE_LIMITED_ERROR_TYPE = "CONNECTION_RATE_LIMITED"
CONNECTION_PROVIDER_ERROR_TYPE = "CONNECTION_PROVIDER_ERROR"
_MAX_PROVIDER_ERROR_CHARS = 300


async def wait_out_rate_limit(seconds: float) -> None:
    """Wait before retrying a rate-limited provider request; the one place connection clients pause."""
    await asyncio.sleep(seconds)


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
        request_kwargs = dict(kwargs)
        overrides = dict(request_kwargs.pop("headers", None) or {})
        if any(name.lower() == "authorization" for name in overrides):
            raise ValueError("Connection requests must not set Authorization; the connection supplies it")
        headers = httpx.Headers(dict(self._binding.spec.request_headers))
        headers.update(overrides)
        headers["Authorization"] = f"Bearer {secret.access_token}"
        try:
            return await self._http.request(method, url, headers=headers, follow_redirects=False, **request_kwargs)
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

        A 401 refreshes the token once and retries. A rate-limited response is retried after the wait the
        provider asks for, within the manifest's rate-limit policy; beyond it the call fails with
        ``CONNECTION_RATE_LIMITED``. Redirect responses are returned as-is, never followed.
        """
        if "follow_redirects" in kwargs or "auth" in kwargs:
            raise ValueError("Connection requests manage redirects and authentication themselves")
        resolved = self._resolve_url(url)
        policy = self._binding.spec.rate_limit
        refreshed = False
        retries = 0
        while True:
            secret = await self._secret(force=False)
            response = await self._send(method, resolved, secret=secret, kwargs=kwargs)
            if response.status_code == 401 and self._binding.record.offline and not refreshed:
                await response.aclose()
                await self._secret(force=True)
                refreshed = True
                continue
            if not _is_rate_limited(response, policy):
                return response
            wait_seconds = _rate_limit_wait_seconds(response, policy, attempt=retries)
            await response.aclose()
            if retries >= policy.max_retries or wait_seconds > policy.max_wait_seconds:
                raise self._rate_limited(wait_seconds=wait_seconds, status_code=response.status_code)
            logger.info(
                "Connection request was rate limited; retrying",
                event="connections.client.rate_limited_retry",
                data={
                    "tool_name": self._tool_name,
                    "provider_id": self._binding.record.provider_id,
                    "http_status": response.status_code,
                    "wait_seconds": wait_seconds,
                    "attempt": retries + 1,
                },
            )
            await wait_out_rate_limit(wait_seconds)
            retries += 1

    def _rate_limited(self, *, wait_seconds: float, status_code: int) -> ToolError:
        display_name = self._binding.manifest.display_name
        return ToolError(
            f"{display_name} is rate limiting requests; try again in {math.ceil(wait_seconds)} seconds.",
            tool_name=self._tool_name,
            details={
                "provider_id": self._binding.record.provider_id,
                "http_status": status_code,
                "retry_after_seconds": math.ceil(wait_seconds),
            },
            is_retryable=True,
            error_type=CONNECTION_RATE_LIMITED_ERROR_TYPE,
        )

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def json(self, method: str, url: str, **kwargs: Any) -> Any:
        """Send a request and return its JSON body; a non-2xx response fails with ``CONNECTION_PROVIDER_ERROR``."""
        response = await self.request(method, url, **kwargs)
        self._raise_for_status(response)
        try:
            return response.json()
        except ValueError as exc:
            raise ToolError(
                f"{self._binding.manifest.display_name} returned a response that is not JSON.",
                tool_name=self._tool_name,
                details={"provider_id": self._binding.record.provider_id, "http_status": response.status_code},
                is_retryable=False,
                error_type=CONNECTION_PROVIDER_ERROR_TYPE,
            ) from exc

    async def text(self, method: str, url: str, **kwargs: Any) -> str:
        """Send a request and return its body as text; a non-2xx response fails with ``CONNECTION_PROVIDER_ERROR``."""
        response = await self.request(method, url, **kwargs)
        self._raise_for_status(response)
        return response.text

    def _raise_for_status(self, response: httpx.Response) -> None:
        if 200 <= response.status_code < 300:
            return
        display_name = self._binding.manifest.display_name
        reason = _provider_error_message(response)
        raise ToolError(
            redact_text(f"{display_name} returned HTTP {response.status_code}" + (f": {reason}" if reason else ".")),
            tool_name=self._tool_name,
            details={"provider_id": self._binding.record.provider_id, "http_status": response.status_code},
            is_retryable=response.status_code >= 500,
            error_type=CONNECTION_PROVIDER_ERROR_TYPE,
        )

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def _secret(self, *, force: bool) -> OAuthTokenSecret:
        return await _fresh_secret(self._tool_name, self._binding, force=force)


def _provider_error_message(response: httpx.Response) -> str | None:
    """The provider's own error message (``error.message`` or ``message``), shortened for the model."""
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    message = error.get("message") if isinstance(error, dict) else payload.get("message")
    if not isinstance(message, str) or not message.strip():
        return None
    return message.strip()[:_MAX_PROVIDER_ERROR_CHARS]


def _is_rate_limited(response: httpx.Response, policy: ConnectionRateLimitPolicy) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if "retry-after" in response.headers:
        return True
    return policy.quota_remaining_header is not None and response.headers.get(policy.quota_remaining_header) == "0"


def _rate_limit_wait_seconds(response: httpx.Response, policy: ConnectionRateLimitPolicy, *, attempt: int) -> float:
    seconds = parse_retry_after(response.headers.get("retry-after"))
    if seconds is not None:
        return seconds
    if policy.quota_reset_header is not None:
        reset = response.headers.get(policy.quota_reset_header)
        if reset is not None and reset.strip().isdigit():
            return max(0.0, int(reset.strip()) - utc_now_aware().timestamp())
    return float(2**attempt)


async def _fresh_secret(tool_name: str, binding: _Binding, *, force: bool) -> OAuthTokenSecret:
    try:
        record, secret = await fresh_connection_secret(binding.record, force=force)
    except ConnectionReauthRequiredError as exc:
        raise ConnectionRequiredError(
            tool_name=tool_name,
            missing=(_missing(binding.requirement, reason="needs_reauth", record=exc.record),),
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

    def __init__(
        self,
        *,
        tool_name: str,
        bindings: Mapping[str, _Binding],
        api_keys: Mapping[str, WorkspaceApiKey],
    ) -> None:
        self._tool_name = tool_name
        self._bindings = dict(bindings)
        self._api_keys = dict(api_keys)
        self._http: httpx.AsyncClient | None = None

    def _issue_api_key(self, key: str) -> WorkspaceApiKey:
        api_key = self._api_keys.get(key)
        if api_key is None:
            declared = ", ".join(sorted(self._api_keys)) or "none"
            raise ToolError(
                f"{self._tool_name} did not declare a workspace connection to {key!r} (declared: {declared}).",
                tool_name=self._tool_name,
                details={"provider_id": key},
                is_retryable=False,
                error_type=CONNECTION_EGRESS_DENIED_ERROR_TYPE,
            )
        logger.info(
            "Issued a workspace key to a tool",
            event="connections.workspace_key_issued",
            data={
                "tool_name": self._tool_name,
                "provider_id": api_key.provider_id,
                "connection_id": api_key.connection_id,
                "source": api_key.source,
            },
        )
        return api_key

    def api_key(self, provider: str) -> WorkspaceApiKey:
        """The workspace key of a declared ``Connection(provider, owner="workspace")``."""
        return self._issue_api_key(provider)

    def selected_api_key(self, capability: str) -> WorkspaceApiKey:
        """The key of the provider the workspace chose for a declared ``Connection(capabilities=[capability])``."""
        return self._issue_api_key(f"capability:{capability}")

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
            self._http = create_http_client(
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
    *,
    reason: Any,
    record: ConnectionRecord | None,
) -> MissingConnection:
    return MissingConnection(
        provider_id=requirement.key,
        provider_display_name=connection_provider_display_name(requirement.key),
        owner="user",
        capabilities=requirement.capabilities,
        reason=reason,
        connection_id=record.id if record is not None else None,
        account_label=record.label if record is not None else None,
    )


def _configuration_error(tool_name: str, message: str, *, details: dict[str, str]) -> ToolError:
    return ToolError(
        message,
        tool_name=tool_name,
        details=details,
        is_retryable=False,
        error_type="CONFIGURATION_ERROR",
    )


async def _selected_provider(tool_name: str, capability: str) -> str:
    """The provider the workspace uses for a selectable capability (only ``web_search`` exists)."""

    if capability != "web_search":
        raise ValueError(f"No provider selection exists for capability {capability!r}")
    tenant = get_current_tenant()
    try:
        return await resolve_web_search_provider(await get_tenant_web_search_provider(), tenant_id=tenant)
    except WebSearchProviderUnresolved as exc:
        details = (
            integration_error_details(exc.integration_id)
            if exc.integration_id is not None
            else {"capability": capability}
        )
        raise _configuration_error(tool_name, str(exc), details=details) from exc


async def _bind_workspace_keys(
    tool_name: str, requirements: tuple[Connection, ...], *, session: AsyncSession | None = None
) -> dict[str, WorkspaceApiKey]:
    provider_by_key: dict[str, str] = {}
    for requirement in requirements:
        if requirement.provider is not None:
            provider_by_key[requirement.key] = requirement.provider
        else:
            provider_by_key[requirement.key] = await _selected_provider(tool_name, requirement.capabilities[0])
    async with session_scope(await get_database(), session) as scoped:
        resolved = await resolve_workspace_api_keys(scoped, provider_ids=tuple(dict.fromkeys(provider_by_key.values())))
    keys: dict[str, WorkspaceApiKey] = {}
    for key, provider_id in provider_by_key.items():
        result = resolved[provider_id]
        if isinstance(result, WorkspaceApiKeyUnavailable):
            raise _configuration_error(
                tool_name,
                f"{str(result).removesuffix('.')}; tell the user an admin can add one in Integrations settings. "
                "Do not retry.",
                details=integration_error_details(provider_id),
            )
        keys[key] = result
    return keys


class _ConnectionIdentity(Protocol):
    @property
    def tenant_id(self) -> str | None: ...

    @property
    def account_user_id(self) -> str | None: ...


class _ConnectionRuntime(Protocol):
    @property
    def identity(self) -> _ConnectionIdentity: ...


async def bind_tool_connections(
    *, tool_name: str, requirements: tuple[Connection, ...], runtime: _ConnectionRuntime
) -> ToolConnections:
    """Resolve every requirement: the invoking member's default account for each ``owner="user"`` one, or raise
    ``ConnectionRequiredError``; then the workspace key for each ``owner="workspace"`` one, or raise a
    ``CONFIGURATION_ERROR``."""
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
    member_requirements = tuple(requirement for requirement in requirements if requirement.owner == "user")
    workspace_requirements = tuple(requirement for requirement in requirements if requirement.owner == "workspace")
    bindings = await _bind_member_accounts(tool_name, member_requirements, runtime) if member_requirements else {}
    api_keys = await _bind_workspace_keys(tool_name, workspace_requirements) if workspace_requirements else {}
    return ToolConnections(tool_name=tool_name, bindings=bindings, api_keys=api_keys)


async def _bind_member_accounts(
    tool_name: str,
    requirements: tuple[Connection, ...],
    runtime: _ConnectionRuntime,
    *,
    session: AsyncSession | None = None,
) -> dict[str, _Binding]:
    # A tool can outlive its provider being turned off; its requirement is then unavailable, never resolved.
    manifests = {requirement.key: CONNECTION_PROVIDERS.get(requirement.key) for requirement in requirements}
    disabled = tuple(
        _missing(
            requirement, reason=unmet_reason(requirement.capabilities, None, provider_registered=False), record=None
        )
        for requirement in requirements
        if manifests[requirement.key] is None
    )
    if disabled:
        raise ConnectionRequiredError(tool_name=tool_name, missing=disabled)
    owner_user_id = runtime.identity.account_user_id
    if owner_user_id is None:
        raise ConnectionRequiredError(
            tool_name=tool_name,
            missing=tuple(
                _missing(requirement, reason="no_personal_account", record=None) for requirement in requirements
            ),
        )
    async with session_scope(await get_database(), session) as scoped:
        records = await default_user_connections(
            scoped,
            owner_user_id=owner_user_id,
            provider_ids=tuple(requirement.key for requirement in requirements),
        )
    missing: list[MissingConnection] = []
    bindings: dict[str, _Binding] = {}
    for requirement in requirements:
        manifest = manifests[requirement.key]
        if manifest is None:
            raise ValueError(f"Provider {requirement.key!r} is not registered")
        record = records.get(requirement.key)
        reason = unmet_reason(requirement.capabilities, record, provider_registered=True)
        if reason is not None or record is None:
            missing.append(_missing(requirement, reason=reason, record=record))
        else:
            spec = manifest.connection
            if spec is None:
                raise ValueError(f"Provider {requirement.key!r} has no connection section")
            bindings[requirement.key] = _Binding(requirement=requirement, manifest=manifest, spec=spec, record=record)
    if missing:
        raise ConnectionRequiredError(tool_name=tool_name, missing=tuple(missing))
    return bindings


__all__ = [
    "CONNECTION_EGRESS_DENIED_ERROR_TYPE",
    "CONNECTION_PROVIDER_ERROR_TYPE",
    "CONNECTION_RATE_LIMITED_ERROR_TYPE",
    "ConnectionAuth",
    "ConnectionHttpClient",
    "ToolConnections",
    "bind_tool_connections",
    "connection_http_transport",
]
