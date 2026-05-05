"""Tenant identifier helpers.

The connector trusts the per-tenant Secrets Manager payload for every
Snowflake SQL identifier (account/user/role/warehouse/database/schema),
so this module only needs the secret-path normalizer — the segment of
``snowflake/{env}/tenant/{normalized}/read-only-agent-key`` that maps a
raw tenant slug to a stable, byte-for-byte match with the API
provisioner's path.
"""

from __future__ import annotations

import re

_NON_SECRET_PATH_CHAR = re.compile(r"[^a-z0-9_]")


def normalize_tenant_for_secret_path(tenant: str) -> str:
    """Normalize a tenant for the AWS Secrets Manager path segment.

    Mirrors `normalizeTenantForSecret` in the API: lowercase, then collapse
    every char outside `[a-z0-9_]` to `_`. The provisioner owns this rule;
    the connector must match it byte-for-byte to resolve the same secret.
    """
    return _NON_SECRET_PATH_CHAR.sub("_", (tenant or "").lower())
