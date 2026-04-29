"""Tenant identifier helpers shared with the Syncly API.

Snowflake resource names (DB, role, user, warehouse) are derived from the
tenant slug + environment. The hashing rule for >20-char tenants and the
env-hyphen-strip rule must match `api/src/utils/tenant.ts` exactly,
otherwise agentflow will resolve to a different Snowflake database than
the API for the same tenant.
"""

from __future__ import annotations

import hashlib
import os
import re

_NON_ALPHANUMERIC = re.compile(r"[^a-z0-9]")


def normalize_env_for_snowflake(env: str) -> str:
    """Strip everything after the first hyphen (`DEV-NEXT` -> `DEV`).

    `dev-next` and `dev` deliberately share the same Snowflake
    infrastructure; only S3 buckets use the raw env value.
    """
    return env.split("-", 1)[0]


def normalize_tenant_identifier(tenant: str) -> str:
    """Compact tenants longer than 20 chars to a 15-char SQL-safe slug.

    For tenants <=20 chars: return unchanged (backward-compatible with the
    API). For longer tenants: 5-char alphanumeric prefix (right-padded with
    `0`) plus the first 10 chars of sha256(original).
    """
    original = tenant or ""
    if len(original) <= 20:
        return original

    clean = _NON_ALPHANUMERIC.sub("", original.lower())
    prefix = clean[:5].ljust(5, "0")
    hash_suffix = hashlib.sha256(original.encode("utf-8")).hexdigest()[:10]
    return f"{prefix}{hash_suffix}"


def build_tenant_database_name(tenant: str) -> str:
    """Build the `{NORMALIZED_TENANT}_{ENV}_DB` Snowflake database name."""
    normalized_tenant = normalize_tenant_identifier(tenant).upper()
    normalized_env = normalize_env_for_snowflake(os.getenv("ENVIRONMENT", "dev").upper())
    return f"{normalized_tenant}_{normalized_env}_DB"
