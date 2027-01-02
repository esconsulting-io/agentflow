"""OAuth client identification for agent MCP servers: Client ID Metadata Documents and stateless DCR.

Two kinds of ``client_id`` are accepted:

* An ``https://`` URL — a Client ID Metadata Document (CIMD). The document is fetched with SSRF guards (https only,
  DNS name only, every resolved address public, the connection pinned to the vetted address, no redirects, 5s
  timeout, 64KB cap) and cached briefly. Its ``client_id`` must equal the URL.
* ``mcpc_<signed ticket>`` — issued by stateless dynamic client registration. The ticket carries the validated
  metadata, so nothing is stored. Its ``client_name`` is self-asserted and shown as unverified.

A redirect URI must be registered by the client AND allowed by policy: loopback ``http://localhost|127.0.0.1|[::1]``
on any port (RFC 8252 §7.3) or an exact entry of ``AGENT_MCP_ALLOWED_REDIRECT_URIS``. Clients can advertise multiple
platforms together. Only permitted callbacks enter the registration, including the signed DCR ticket.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import json
import socket
from typing import Any, Final, Literal
from urllib.parse import SplitResult, urlsplit

import httpx

from agentflow_core.app.mcp_server.oauth.tickets import TicketError, sign_ticket, verify_ticket
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.local_ttl_cache import MISSING, TtlLruCache

DCR_CLIENT_ID_PREFIX: Final = "mcpc_"
CLAUDE_CODE_CLIENT_ID: Final = "https://claude.ai/oauth/claude-code-client-metadata"
MAX_REDIRECT_URIS: Final = 10
MAX_REDIRECT_URI_LENGTH: Final = 512
MAX_CLIENT_NAME_LENGTH: Final = 255
MAX_CLIENT_ID_URL_LENGTH: Final = 512
CIMD_TIMEOUT_SECONDS: Final = 5.0
CIMD_MAX_BYTES: Final = 64 * 1024
CIMD_CACHE_TTL_SECONDS: Final = 300.0
CIMD_CACHE_MAX_ENTRIES: Final = 256

_LOOPBACK_HOSTS: Final = frozenset({"localhost", "127.0.0.1", "::1"})
_KNOWN_DESTINATIONS: Final = {
    "https://claude.ai/api/mcp/auth_callback": "Claude (claude.ai)",
    "https://claude.com/api/mcp/auth_callback": "Claude (claude.com)",
}

# Test seam: an ``httpx`` transport used for CIMD fetches instead of the network.
cimd_transport: httpx.AsyncBaseTransport | None = None
cimd_cache: TtlLruCache[tuple[str, frozenset[str]], ClientRegistration] = TtlLruCache(
    max_entries=CIMD_CACHE_MAX_ENTRIES, ttl_seconds=CIMD_CACHE_TTL_SECONDS
)


class ClientError(Exception):
    """The client could not be identified. ``description`` is safe to show on an error page."""

    def __init__(self, description: str) -> None:
        super().__init__(description)
        self.description = description


class ClientMetadataError(Exception):
    """RFC 7591 ``invalid_client_metadata`` / ``invalid_redirect_uri``."""

    def __init__(self, error: Literal["invalid_client_metadata", "invalid_redirect_uri"], description: str) -> None:
        super().__init__(description)
        self.error = error
        self.description = description


@dataclass(frozen=True, slots=True)
class ClientRegistration:
    client_id: str
    client_name: str | None
    redirect_uris: tuple[str, ...]
    kind: Literal["cimd", "dcr"]

    @property
    def verified_host(self) -> str | None:
        """The host that vouches for this client (CIMD only)."""
        return urlsplit(self.client_id).hostname if self.kind == "cimd" else None


def _split(uri: str) -> SplitResult | None:
    try:
        parts = urlsplit(uri)
        _ = parts.port
    except ValueError:
        return None
    return parts


def is_loopback_redirect_uri(uri: str) -> bool:
    parts = _split(uri)
    return bool(
        parts is not None
        and parts.scheme == "http"
        and parts.hostname in _LOOPBACK_HOSTS
        and not parts.username
        and not parts.password
        and not parts.fragment
    )


def redirect_uri_allowed_by_policy(uri: str, allowed: frozenset[str]) -> bool:
    return uri in allowed or is_loopback_redirect_uri(uri)


def redirect_uri_matches_registration(uri: str, registered: tuple[str, ...]) -> bool:
    """Exact match, or a loopback match that ignores only the port (RFC 8252 §7.3)."""
    if uri in registered:
        return True
    if not is_loopback_redirect_uri(uri):
        return False
    requested = _split(uri)
    if requested is None:  # unreachable: a loopback redirect URI always splits
        return False
    for candidate in registered:
        if not is_loopback_redirect_uri(candidate):
            continue
        parts = _split(candidate)
        if parts is not None and (parts.scheme, parts.hostname, parts.path, parts.query) == (
            requested.scheme,
            requested.hostname,
            requested.path,
            requested.query,
        ):
            return True
    return False


def describe_redirect_destination(uri: str, client: ClientRegistration) -> str:
    """Plain-language description of where the authorization code will be sent, for the consent page."""
    if is_loopback_redirect_uri(uri):
        if client.client_id == CLAUDE_CODE_CLIENT_ID:
            return "Claude Code on this computer"
        return "an application on this computer"
    known = _KNOWN_DESTINATIONS.get(uri)
    if known is not None:
        return known
    return urlsplit(uri).hostname or uri


def validate_client_metadata(
    document: Any, *, allowed_redirect_uris: frozenset[str], kind: Literal["cimd", "dcr"]
) -> tuple[str | None, tuple[str, ...]]:
    """Validate client metadata and return ``(client_name, redirect_uris)``.

    CIMD documents advertise capabilities across servers, so additional grant and response types are permitted
    when authorization code is supported. DCR requests register capabilities with this server and stay restricted
    to the grant and response types it implements.
    """
    if not isinstance(document, dict):
        raise ClientMetadataError("invalid_client_metadata", "Client metadata must be a JSON object")
    redirect_uris = document.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > MAX_REDIRECT_URIS
        or not all(isinstance(uri, str) and 0 < len(uri) <= MAX_REDIRECT_URI_LENGTH for uri in redirect_uris)
    ):
        raise ClientMetadataError(
            "invalid_redirect_uri",
            f"redirect_uris must be a list of 1-{MAX_REDIRECT_URIS} URIs of at most {MAX_REDIRECT_URI_LENGTH} chars",
        )
    permitted = tuple(uri for uri in redirect_uris if redirect_uri_allowed_by_policy(uri, allowed_redirect_uris))
    if not permitted:
        raise ClientMetadataError("invalid_redirect_uri", "None of the redirect_uris are permitted")
    client_name = document.get("client_name")
    if client_name is not None and (
        not isinstance(client_name, str) or not client_name.strip() or len(client_name) > MAX_CLIENT_NAME_LENGTH
    ):
        raise ClientMetadataError(
            "invalid_client_metadata", f"client_name must be a non-empty string of at most {MAX_CLIENT_NAME_LENGTH}"
        )
    auth_method = document.get("token_endpoint_auth_method", "none")
    if auth_method != "none":
        raise ClientMetadataError("invalid_client_metadata", "token_endpoint_auth_method must be 'none'")
    grant_types = document.get("grant_types", ["authorization_code"])
    if (
        not isinstance(grant_types, list)
        or not all(isinstance(grant_type, str) for grant_type in grant_types)
        or "authorization_code" not in grant_types
    ):
        raise ClientMetadataError(
            "invalid_client_metadata", "grant_types must be a list of strings including authorization_code"
        )
    if kind == "dcr" and not set(grant_types) <= {"authorization_code", "refresh_token"}:
        raise ClientMetadataError(
            "invalid_client_metadata", "grant_types must include authorization_code and may add refresh_token"
        )
    response_types = document.get("response_types", ["code"])
    if (
        not isinstance(response_types, list)
        or not all(isinstance(response_type, str) for response_type in response_types)
        or "code" not in response_types
    ):
        raise ClientMetadataError("invalid_client_metadata", "response_types must be a list of strings including code")
    if kind == "dcr" and response_types != ["code"]:
        raise ClientMetadataError("invalid_client_metadata", "response_types must be ['code']")
    return client_name, permitted


def register_dcr_client(document: Any, *, allowed_redirect_uris: frozenset[str]) -> ClientRegistration:
    client_name, redirect_uris = validate_client_metadata(
        document, allowed_redirect_uris=allowed_redirect_uris, kind="dcr"
    )
    ticket = sign_ticket("client", {"client_name": client_name, "redirect_uris": list(redirect_uris)}, ttl_seconds=None)
    return ClientRegistration(
        client_id=DCR_CLIENT_ID_PREFIX + ticket, client_name=client_name, redirect_uris=redirect_uris, kind="dcr"
    )


def _dcr_client(client_id: str, allowed_redirect_uris: frozenset[str]) -> ClientRegistration:
    try:
        claims = verify_ticket("client", client_id.removeprefix(DCR_CLIENT_ID_PREFIX), expiring=False)
    except TicketError as exc:
        raise ClientError("This client registration is not recognised.") from exc
    try:
        client_name, redirect_uris = validate_client_metadata(
            {"client_name": claims.get("client_name"), "redirect_uris": claims.get("redirect_uris")},
            allowed_redirect_uris=allowed_redirect_uris,
            kind="dcr",
        )
    except ClientMetadataError as exc:
        raise ClientError("This client registration is no longer permitted.") from exc
    return ClientRegistration(client_id=client_id, client_name=client_name, redirect_uris=redirect_uris, kind="dcr")


def _validate_cimd_url(url: str) -> str:
    """Return the hostname of an acceptable client metadata URL."""
    parts = _split(url)
    if (
        parts is None
        or len(url) > MAX_CLIENT_ID_URL_LENGTH
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
        or parts.port not in (None, 443)
        or parts.path in ("", "/")
    ):
        raise ClientError("The client_id URL is not a valid client metadata document URL.")
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        return parts.hostname
    raise ClientError("The client_id URL must use a DNS name.")


def _is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def resolve_host(hostname: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def _fetch_cimd_document(url: str) -> Any:
    hostname = _validate_cimd_url(url)
    try:
        addresses = await asyncio.wait_for(resolve_host(hostname), timeout=CIMD_TIMEOUT_SECONDS)
    except (OSError, TimeoutError) as exc:
        raise ClientError("The client metadata document host could not be resolved.") from exc
    if not addresses or not all(_is_public_address(address) for address in addresses):
        raise ClientError("The client metadata document host is not publicly routable.")
    address = addresses[0]
    pinned_host = f"[{address}]" if ":" in address else address
    parts = urlsplit(url)
    pinned_url = f"https://{pinned_host}{parts.path}" + (f"?{parts.query}" if parts.query else "")
    try:
        async with (
            create_http_client(
                transport=cimd_transport, follow_redirects=False, timeout=CIMD_TIMEOUT_SECONDS, trust_env=False
            ) as client,
            client.stream(
                "GET",
                pinned_url,
                headers={"Host": hostname, "Accept": "application/json"},
                extensions={"sni_hostname": hostname},
            ) as response,
        ):
            if response.status_code != 200:
                raise ClientError("The client metadata document could not be retrieved.")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > CIMD_MAX_BYTES:
                    raise ClientError("The client metadata document is too large.")
    except httpx.HTTPError as exc:
        raise ClientError("The client metadata document could not be retrieved.") from exc
    try:
        return json.loads(bytes(body))
    except ValueError as exc:
        raise ClientError("The client metadata document is not valid JSON.") from exc


async def _cimd_client(client_id: str, allowed_redirect_uris: frozenset[str]) -> ClientRegistration:
    # The cached registration contains only the subset permitted by this policy.
    key = (client_id, allowed_redirect_uris)
    cached = cimd_cache.get(key)
    if cached is not MISSING:
        return cached
    document = await _fetch_cimd_document(client_id)
    if not isinstance(document, dict) or document.get("client_id") != client_id:
        raise ClientError("The client metadata document does not match its client_id URL.")
    try:
        client_name, redirect_uris = validate_client_metadata(
            document, allowed_redirect_uris=allowed_redirect_uris, kind="cimd"
        )
    except ClientMetadataError as exc:
        raise ClientError(f"The client metadata document is not acceptable: {exc.description}") from exc
    registration = ClientRegistration(
        client_id=client_id, client_name=client_name, redirect_uris=redirect_uris, kind="cimd"
    )
    cimd_cache.set(key, registration)
    return registration


async def resolve_client(client_id: str, *, allowed_redirect_uris: frozenset[str]) -> ClientRegistration:
    if client_id.startswith("https://"):
        return await _cimd_client(client_id, allowed_redirect_uris)
    if client_id.startswith(DCR_CLIENT_ID_PREFIX):
        return _dcr_client(client_id, allowed_redirect_uris)
    raise ClientError("The client_id is not recognised.")
