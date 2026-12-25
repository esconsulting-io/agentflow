"""Tenant-list helpers for Slack integration process configuration."""

from __future__ import annotations

import re

from agentflow_core.config import environment as envvars
from agentflow_core.database.connection import get_initialized_tenants, validate_tenant_name
from agentflow_core.database_endpoint import make_database_url


def configured_slack_tenants(
    *,
    explicit_tenants: str | None = None,
    include_process_tenants: bool = True,
    include_initialized: bool = True,
) -> list[str]:
    """Return validated tenant database names from Slack process configuration."""
    raw_sources = [explicit_tenants]
    if include_process_tenants:
        raw_sources.extend(
            [
                envvars.TENANT_NAMES.get(),
                envvars.PREWARM_TENANTS.get(),
                envvars.TENANT.get(),
                _database_url_tenant(),
            ]
        )
    names: list[str] = []
    seen: set[str] = set()
    for raw in raw_sources:
        if not raw:
            continue
        for part in re.split(r"[\s,]+", raw):
            if not part:
                continue
            tenant_name = validate_tenant_name(part)
            if tenant_name in seen:
                continue
            names.append(tenant_name)
            seen.add(tenant_name)

    if include_initialized:
        for tenant_name in get_initialized_tenants():
            tenant_name = validate_tenant_name(tenant_name)
            if tenant_name not in seen:
                names.append(tenant_name)
                seen.add(tenant_name)
    return names


def _database_url_tenant() -> str | None:
    database_url = envvars.DATABASE_URL.get()
    if not database_url:
        return None
    return make_database_url(database_url).database or None
