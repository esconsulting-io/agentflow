"""Authenticated identity for encrypted MCP and LLM values.

The identity comes from the caller's trusted row and tenant, never from the ciphertext.
Natural keys identify MCP credential and registration rows across upserts.
"""

from __future__ import annotations

import json
from typing import Literal

from agentflow_core.database.connection import require_matching_tenant_identity, require_resolved_tenant_name

SecretDomain = Literal["mcp_server", "mcp_credential", "mcp_registration", "mcp_flow", "llm_configuration"]


def secret_associated_data(domain: SecretDomain, *identity: str | None, tenant: str | None = None) -> bytes:
    """Bind a secret to its domain, tenant and immutable row/owner identity."""
    tenant = require_resolved_tenant_name() if tenant is None else require_matching_tenant_identity(tenant)
    if not identity or any(value is not None and (not isinstance(value, str) or not value) for value in identity):
        raise ValueError("Secret identity must contain non-empty strings or explicit null owners")
    return json.dumps(
        {"v": 1, "domain": domain, "tenant": tenant, "identity": identity},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
