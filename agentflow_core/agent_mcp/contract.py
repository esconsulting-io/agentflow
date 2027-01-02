"""Wire contract for exposing an agent as an MCP server.

Each exposed agent has its own MCP server URL, ``{AGENT_MCP_PUBLIC_BASE_URL}/mcp/x/{public_id}``. ``public_id`` is an
opaque, random identifier minted when the exposure is created. It never names the tenant: the tenant comes from the
verified access token. AgentFlow is the OAuth authorization server for these URLs (issuer = the public base URL) and
binds every access token to exactly one resource URL (RFC 8707 audience). The configured identity provider is only the
upstream login.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import secrets
from typing import Final, Literal, get_args

AgentMcpToolName = Literal[
    "get_prompt",
    "list_skills",
    "get_skill",
    "list_knowledgebases",
    "search_knowledgebase",
    "read_knowledgebase_document",
    "ask_agent",
]
AGENT_MCP_TOOL_NAMES: Final[tuple[AgentMcpToolName, ...]] = get_args(AgentMcpToolName)
# ``ask_agent`` runs a full agent turn as the signed-in user, so its tools can change data. An admin must enable it
# explicitly per exposure; ``get_agent_run`` is its companion (fetch a run that outlived one call) and is listed
# whenever ``ask_agent`` is, never on its own.
ASK_AGENT_TOOL: Final = "ask_agent"
GET_AGENT_RUN_TOOL: Final = "get_agent_run"

INBOX_SCOPE: Final = "agentflow:inbox"
MCP_SCOPE: Final = "agentflow:mcp"
READ_SCOPE: Final = "agentflow:read"
RUN_SCOPE: Final = "agentflow:run"
OFFLINE_ACCESS_SCOPE: Final = "offline_access"
MCP_SCOPES: Final[tuple[str, ...]] = (MCP_SCOPE,)
# Scopes a client may request. ``offline_access`` is advertised so Claude asks for a refresh token.
SUPPORTED_SCOPES: Final[tuple[str, ...]] = (READ_SCOPE, RUN_SCOPE, MCP_SCOPE, OFFLINE_ACCESS_SCOPE)

PUBLIC_ID_PREFIX: Final = "agx_"
PUBLIC_ID_RE: Final = re.compile(r"^agx_[A-Za-z0-9_-]{22}$")
SERVER_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

INBOX_MCP_PATH: Final = "/mcp/inbox"
INBOX_SCOPES: Final = (INBOX_SCOPE, OFFLINE_ACCESS_SCOPE)
MCP_ROUTE_PREFIX: Final = "/mcp/x"
PROTECTED_RESOURCE_METADATA_PREFIX: Final = "/.well-known/oauth-protected-resource"
AUTHORIZATION_SERVER_METADATA_PATH: Final = "/.well-known/oauth-authorization-server"
OAUTH_PREFIX: Final = "/oauth"


def new_public_id() -> str:
    """A fresh opaque exposure identifier (128 bits of entropy)."""
    return PUBLIC_ID_PREFIX + secrets.token_urlsafe(16)


def agent_mcp_resource_path(public_id: str) -> str:
    return f"{MCP_ROUTE_PREFIX}/{public_id}"


def agent_mcp_resource_url(base_url: str, public_id: str) -> str:
    """Canonical resource URL. ``base_url`` is a configured origin, never a request Host header."""
    return f"{base_url.rstrip('/')}{agent_mcp_resource_path(public_id)}"


def protected_resource_metadata_url(base_url: str, public_id: str) -> str:
    return f"{base_url.rstrip('/')}{PROTECTED_RESOURCE_METADATA_PREFIX}{agent_mcp_resource_path(public_id)}"


def default_server_name(agent_name: str) -> str:
    """Slug an agent name into a valid MCP server name, e.g. ``MainAgent`` -> ``mainagent``."""
    slug = re.sub(r"[^a-z0-9_-]+", "-", agent_name.lower()).strip("-_")[:64]
    return slug if slug and SERVER_NAME_RE.match(slug) else "agentflow-agent"


@dataclass(frozen=True, slots=True)
class McpResource:
    """An explicit target. Only an inbox has no public ID. An omitted token request target has no McpResource."""

    public_id: str | None

    @property
    def is_inbox(self) -> bool:
        return self.public_id is None

    def url(self, issuer: str) -> str:
        if self.public_id is None:
            return f"{issuer}{INBOX_MCP_PATH}"
        return agent_mcp_resource_url(issuer, self.public_id)
