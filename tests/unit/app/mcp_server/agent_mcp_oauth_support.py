"""Constants shared by the agent MCP OAuth authorization-server tests."""

from __future__ import annotations

BASE_URL = "https://api.agentflow.test"
AUTH0_ISSUER = "https://login.agentflow.test/"
TENANT = "acme"
PUBLIC_ID = "agx_AAAAAAAAAAAAAAAAAAAAAA"
OTHER_PUBLIC_ID = "agx_BBBBBBBBBBBBBBBBBBBBBB"
RESOURCE = f"{BASE_URL}/mcp/x/{PUBLIC_ID}"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
