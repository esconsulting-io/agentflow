#!/usr/bin/env python3
"""
Run AgentFlow database migrations for all tenants.

Tenant resolution order:
1. TENANT override (single tenant)
2. Explicit tenant list from TENANT_NAMES or TENANT_DATABASES
3. DynamoDB scan of tenants-next (or TENANT_REGISTRY_TABLE override)
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from urllib.parse import quote_plus, urlparse, urlunparse

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).parent.parent
load_dotenv(dotenv_path=PROJECT_ROOT / ".env")

TENANT_LIST_ENV_VARS = ("TENANT_NAMES", "TENANT_DATABASES")
DEFAULT_TENANT_REGISTRY_TABLE = "tenants-next"
DEFAULT_AWS_REGION = "us-east-1"
TENANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


def normalize_tenant_name(tenant_name: str) -> str:
    """Normalize and validate tenant name for use as a PostgreSQL database name."""
    normalized = tenant_name.strip().lower()
    if not normalized:
        raise ValueError("Tenant name cannot be empty")
    if not TENANT_NAME_RE.match(normalized):
        raise ValueError(
            f"Invalid tenant name '{tenant_name}': must be 1-63 lowercase alphanumeric, hyphen, or underscore"
        )
    return normalized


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


def fetch_tenants_from_dynamodb(table_name: str, region_name: str) -> list[str]:
    """
    Scan DynamoDB tenant registry and return tenant slugs.

    Expected table shape: items contain a `tenant` string attribute.
    """
    import boto3

    table = boto3.resource("dynamodb", region_name=region_name).Table(table_name)
    tenants: list[str] = []
    last_evaluated_key: dict[str, object] | None = None

    while True:
        scan_kwargs = {
            "ProjectionExpression": "#tenant",
            "ExpressionAttributeNames": {"#tenant": "tenant"},
        }
        if last_evaluated_key:
            scan_kwargs["ExclusiveStartKey"] = last_evaluated_key

        response = table.scan(**scan_kwargs)
        items = response.get("Items", [])

        for item in items:
            tenant_value = item.get("tenant")
            if isinstance(tenant_value, str) and tenant_value.strip():
                tenants.append(normalize_tenant_name(tenant_value))

        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break

    return dedupe_tenants(tenants)


def resolve_tenants(
    env: Mapping[str, str] | None = None,
    tenant_fetcher: Callable[[str, str], list[str]] | None = None,
) -> list[str]:
    """
    Resolve tenant list using override/list/discovery precedence.

    Precedence:
    - TENANT
    - TENANT_NAMES or TENANT_DATABASES
    - DynamoDB table scan (tenants-next by default)
    """
    env_map = env or os.environ

    tenant_override = env_map.get("TENANT", "").strip()
    if tenant_override:
        tenant = normalize_tenant_name(tenant_override)
        logger.info("Using TENANT override: %s", tenant)
        return [tenant]

    for env_var in TENANT_LIST_ENV_VARS:
        raw_tenant_list = env_map.get(env_var, "").strip()
        if raw_tenant_list:
            tenants = parse_tenant_list(raw_tenant_list)
            logger.info("Using explicit tenant list from %s (%d tenant(s))", env_var, len(tenants))
            return tenants

    table_name = env_map.get("TENANT_REGISTRY_TABLE", DEFAULT_TENANT_REGISTRY_TABLE)
    region_name = env_map.get("AWS_REGION") or env_map.get("AWS_DEFAULT_REGION") or DEFAULT_AWS_REGION
    fetcher = tenant_fetcher or fetch_tenants_from_dynamodb

    tenants = fetcher(table_name, region_name)
    logger.info("Discovered %d tenant(s) from DynamoDB table '%s'", len(tenants), table_name)
    return tenants


def build_tenant_database_url(tenant: str, env: Mapping[str, str] | None = None) -> str:
    """
    Build a tenant-scoped DATABASE_URL where database name equals tenant slug.

    Priority:
    1. AURORA_* variables
    2. DATABASE_URL rewritten to tenant database path
    """
    env_map = env or os.environ
    tenant = normalize_tenant_name(tenant)

    host = env_map.get("AURORA_ENDPOINT")
    username = env_map.get("AURORA_USERNAME")
    password = env_map.get("AURORA_PASSWORD")
    port = env_map.get("AURORA_PORT", "5432")

    if host and username and password is not None:
        encoded_password = quote_plus(password)
        return f"postgresql://{username}:{encoded_password}@{host}:{port}/{tenant}"

    database_url = env_map.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError(
            "Database configuration missing. Set AURORA_ENDPOINT/AURORA_USERNAME/AURORA_PASSWORD or DATABASE_URL."
        )

    parsed = urlparse(database_url)
    if not parsed.scheme:
        raise RuntimeError(f"Invalid DATABASE_URL: {database_url}")
    return urlunparse(parsed._replace(path=f"/{tenant}"))


def run_tenant_migration(tenant: str, env: Mapping[str, str] | None = None) -> bool:
    """Run db_migrate.py for a single tenant."""
    tenant = normalize_tenant_name(tenant)
    child_env = dict(env or os.environ)
    child_env["TENANT"] = tenant
    child_env["DATABASE_URL"] = build_tenant_database_url(tenant, env=child_env)

    logger.info("Running migration for tenant: %s", tenant)
    result = subprocess.run(
        [sys.executable, "scripts/db_migrate.py"],
        cwd=str(PROJECT_ROOT),
        env=child_env,
        check=False,
    )
    success = result.returncode == 0
    if success:
        logger.info("Tenant migration succeeded: %s", tenant)
    else:
        logger.error("Tenant migration failed: %s (exit_code=%s)", tenant, result.returncode)
    return success


def run_all_tenant_migrations(
    tenants: Sequence[str],
    runner: Callable[[str], bool] | None = None,
) -> tuple[list[str], list[str]]:
    """Run migrations across tenants and return (succeeded, failed)."""
    run_tenant = runner or run_tenant_migration
    succeeded: list[str] = []
    failed: list[str] = []

    for tenant in tenants:
        if run_tenant(tenant):
            succeeded.append(tenant)
        else:
            failed.append(tenant)

    return succeeded, failed


def main() -> int:
    """Entry point for tenant-aware migration orchestration."""
    logger.info("=" * 60)
    logger.info("AgentFlow Tenant Migration Orchestrator")
    logger.info("=" * 60)

    try:
        tenants = resolve_tenants()
    except Exception as exc:
        logger.error("Failed to resolve tenants: %s", exc, exc_info=True)
        return 1

    if not tenants:
        logger.warning("No tenants resolved. Nothing to migrate.")
        return 0

    succeeded, failed = run_all_tenant_migrations(tenants)

    logger.info("=" * 60)
    logger.info("Tenant migration summary")
    logger.info("Total: %d | Succeeded: %d | Failed: %d", len(tenants), len(succeeded), len(failed))
    if failed:
        logger.error("Failed tenants: %s", ", ".join(failed))
        logger.info("=" * 60)
        return 1

    logger.info("All tenant migrations completed successfully")
    logger.info("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
