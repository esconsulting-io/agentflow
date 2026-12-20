"""Which identity provider signs users in to the agent MCP server.

The agent MCP server has one upstream login: ``AGENT_MCP_OIDC_*`` (any OpenID Connect provider) or the deprecated
``AGENT_MCP_AUTH0_*`` (Auth0 paths and the ``/oauth/callback/auth0`` callback), which ES-1136 removes. Setting names
from both fails startup. docs/authentication.md is the operator reference; ``app.mcp_server.oauth.config`` validates
the values when the server is enabled.

This module is a leaf of ``config/``: it imports only the standard library.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Protocol

OIDC_LOGIN_SETTINGS = (
    "AGENT_MCP_OIDC_ISSUER",
    "AGENT_MCP_OIDC_CLIENT_ID",
    "AGENT_MCP_OIDC_CLIENT_SECRET",
    "AGENT_MCP_OIDC_AUDIENCE",
    "AGENT_MCP_OIDC_SCOPES",
    "AGENT_MCP_OIDC_AUTHORIZATION_ENDPOINT",
    "AGENT_MCP_OIDC_TOKEN_ENDPOINT",
)
# Deprecated name -> replacement.
DEPRECATED_LOGIN_SETTINGS = {
    "AGENT_MCP_AUTH0_ISSUER": "AGENT_MCP_OIDC_ISSUER",
    "AGENT_MCP_AUTH0_CLIENT_ID": "AGENT_MCP_OIDC_CLIENT_ID",
    "AGENT_MCP_AUTH0_CLIENT_SECRET": "AGENT_MCP_OIDC_CLIENT_SECRET",
    "AGENT_MCP_AUTH0_AUDIENCE": "AGENT_MCP_OIDC_AUDIENCE",
}


class AgentMcpLoginIssuers(Protocol):
    """The ``Settings`` attributes naming the upstream issuer."""

    AGENT_MCP_OIDC_ISSUER: str | None
    AGENT_MCP_AUTH0_ISSUER: str | None


def check_agent_mcp_login_settings(present: Collection[str]) -> None:
    """Fail when both setting families are present in the environment, naming every variable involved.

    ``present`` holds the upper-cased names of the environment variables. An empty value counts as present.
    """
    deprecated = [name for name in DEPRECATED_LOGIN_SETTINGS if name in present]
    current = [name for name in OIDC_LOGIN_SETTINGS if name in present]
    if deprecated and current:
        raise RuntimeError(
            f"{', '.join(deprecated)} (deprecated) and {', '.join(current)} are both set: the agent MCP server has "
            "one sign-in provider, so set only the AGENT_MCP_OIDC_* variables"
        )


def agent_mcp_login_issuer(configuration: AgentMcpLoginIssuers) -> str | None:
    """The configured upstream issuer exactly as set, or ``None`` when neither setting is."""
    if configuration.AGENT_MCP_OIDC_ISSUER is not None:
        return configuration.AGENT_MCP_OIDC_ISSUER
    return configuration.AGENT_MCP_AUTH0_ISSUER
