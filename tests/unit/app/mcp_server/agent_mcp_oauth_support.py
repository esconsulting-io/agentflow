"""Constants and the fake identity provider shared by the agent MCP OAuth authorization-server tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

import httpx

BASE_URL = "https://api.agentflow.test"
# A Keycloak-style issuer: no trailing slash, and endpoints that share nothing with Auth0's paths. The public IP
# literal keeps the URL-safety check off DNS.
OIDC_ISSUER = "https://93.184.215.14/realms/acme"
OIDC_AUTHORIZE_URL = f"{OIDC_ISSUER}/protocol/openid-connect/auth"
OIDC_TOKEN_URL = f"{OIDC_ISSUER}/protocol/openid-connect/token"
OIDC_REVOCATION_URL = f"{OIDC_ISSUER}/protocol/openid-connect/revoke"
OIDC_CALLBACK = "/oauth/callback/oidc"
AUTH0_ISSUER = "https://login.agentflow.test/"
AUTH0_CALLBACK = "/oauth/callback/auth0"
TENANT = "acme"
PUBLIC_ID = "agx_AAAAAAAAAAAAAAAAAAAAAA"
OTHER_PUBLIC_ID = "agx_BBBBBBBBBBBBBBBBBBBBBB"
RESOURCE = f"{BASE_URL}/mcp/x/{PUBLIC_ID}"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@dataclass
class IdentityProvider:
    """The upstream provider: what its discovery document says, and every request AgentFlow's back channel sends it."""

    discovery: dict[str, Any] | Exception = field(
        default_factory=lambda: {
            "issuer": OIDC_ISSUER,
            "jwks_uri": f"{OIDC_ISSUER}/protocol/openid-connect/certs",
            "authorization_endpoint": OIDC_AUTHORIZE_URL,
            "token_endpoint": OIDC_TOKEN_URL,
            "revocation_endpoint": OIDC_REVOCATION_URL,
        }
    )
    response: httpx.Response = field(
        default_factory=lambda: httpx.Response(
            200, json={"access_token": "upstream-access-token", "refresh_token": "upstream-refresh-token"}
        )
    )
    discovery_urls: list[str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)

    async def fetch_discovery(self, url: str) -> dict[str, Any]:
        self.discovery_urls.append(url)
        if isinstance(self.discovery, Exception):
            raise self.discovery
        return self.discovery

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.response

    @property
    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]

    def form(self, index: int = 0) -> dict[str, str]:
        return {name: values[0] for name, values in parse_qs(self.requests[index].content.decode()).items()}
