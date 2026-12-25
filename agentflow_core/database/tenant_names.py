"""Validation shared by discovery and read-only tenant connections."""

from collections.abc import Iterable, Mapping
import re
from urllib.parse import unquote, urlparse

from agentflow_core.database_endpoint import validate_tenant_name as normalize_tenant_name


def parse_tenant_list(raw_tenant_list: str) -> list[str]:
    """Parse a tenant list string supporting comma and whitespace delimiters."""
    tenants = [token for token in re.split(r"[,\s]+", raw_tenant_list.strip()) if token]
    return dedupe_tenants(normalize_tenant_name(tenant) for tenant in tenants)


def dedupe_tenants(tenants: Iterable[str]) -> list[str]:
    """Preserve order while removing duplicates."""
    seen: set[str] = set()
    unique: list[str] = []
    for tenant in tenants:
        if tenant in seen:
            continue
        seen.add(tenant)
        unique.append(tenant)
    return unique


def control_database_name(env: Mapping[str, str]) -> str | None:
    raw_url = env.get("AGENTFLOW_CONTROL_DATABASE_URL", "").strip()
    if not raw_url:
        retired_name = env.get("AGENTFLOW_CONTROL_DATABASE_NAME", "").strip()
        return normalize_tenant_name(retired_name) if retired_name else None
    try:
        parsed = urlparse(raw_url)
    except ValueError:  # its message can hold the host or the credentials
        raise ValueError("AGENTFLOW_CONTROL_DATABASE_URL must be a valid URL") from None
    database_name = unquote(parsed.path.removeprefix("/")).strip().lower()
    if not parsed.scheme or not database_name or "/" in database_name:
        raise ValueError("AGENTFLOW_CONTROL_DATABASE_URL must identify exactly one PostgreSQL database")
    return database_name


def reject_control_database_tenants(tenants: Iterable[str], env: Mapping[str, str]) -> None:
    """Fail when an explicit or derived tenant targets installation control data."""
    control_database = control_database_name(env)
    retired = set(parse_tenant_list(env.get("AGENTFLOW_RETIRED_DATABASE_NAMES", "agentflow_control")))
    if control_database is not None:
        retired.add(control_database)
    selected_tenants = {normalize_tenant_name(tenant) for tenant in tenants}
    if retired & selected_tenants:
        raise ValueError("Retired control database cannot be configured as a tenant database")


DEFAULT_EXCLUDED_DATABASES = frozenset({"postgres", "template0", "template1", "rdsadmin"})


def excluded_tenant_database_names(env: Mapping[str, str]) -> set[str]:
    excluded = set(DEFAULT_EXCLUDED_DATABASES)
    excluded.update(parse_tenant_list(env.get("AGENTFLOW_RETIRED_DATABASE_NAMES", "agentflow_control")))
    for env_var in ("POSTGRES_ADMIN_DB",):
        database_name = env.get(env_var, "").strip().lower()
        if database_name:
            excluded.add(database_name)
    raw_extra = env.get("TENANT_DATABASES_EXCLUDE", "").strip()
    if raw_extra:
        excluded.update(parse_tenant_list(raw_extra))
    control_database = control_database_name(env)
    if control_database is not None:
        excluded.add(control_database)
    return excluded
