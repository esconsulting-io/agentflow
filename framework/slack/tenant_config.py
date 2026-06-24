"""Tenant-list helpers for Slack integration process configuration."""

from __future__ import annotations

import os
import re
from urllib.parse import urlparse

from framework.database.connection import get_initialized_tenants, validate_tenant_name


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
                os.getenv("TENANT_NAMES"),
                os.getenv("PREWARM_TENANTS"),
                os.getenv("TENANT"),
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
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        return None
    return (urlparse(database_url).path or "").lstrip("/") or None
