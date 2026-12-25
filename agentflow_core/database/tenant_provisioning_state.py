"""Database-owned provisioning receipts; no separate installation database is required."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
import hashlib

import psycopg

from agentflow_core.database.tenant_catalog import (
    CATALOG_QUERY,
    TenantCatalog,
    catalog_lock_key,
    comment_statement,
    read_catalog,
)
from agentflow_core.utils.json_types import JsonObject

PHASES = frozenset({"queued", "storage", "migrations", "model_defaults", "bootstrap", "registration", "complete"})


class ProvisioningBusy(RuntimeError):
    """Another operator or worker owns this tenant lifecycle operation."""


def read_receipt(catalog: TenantCatalog | None) -> JsonObject | None:
    receipt = catalog.provisioning if catalog is not None else None
    if receipt is None:
        return None
    if (
        not isinstance(receipt, dict)
        or type(receipt.get("version")) is not int
        or receipt.get("version") != 1
        or not isinstance(receipt.get("phase"), str)
        or receipt["phase"] not in PHASES
        or type(receipt.get("model_defaults_pending")) is not bool
    ):
        raise RuntimeError("Invalid tenant provisioning receipt; operator review is required")
    return receipt


async def write_receipt(connection: psycopg.AsyncConnection, tenant: str, receipt: JsonObject) -> None:
    """Serialize catalog updates independently of the lifecycle lock, including registration on another connection."""
    async with connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock(%s)", (catalog_lock_key(tenant),))
        catalog = await catalog_settings(connection, tenant)
        if catalog is None:
            raise RuntimeError("Tenant provisioning database is not available")
        await connection.execute(comment_statement(replace(catalog, provisioning=receipt)))


async def catalog_settings(connection: psycopg.AsyncConnection, tenant: str) -> TenantCatalog | None:
    # allow[QRY-5/formatted-sql:module-constant]: literal CATALOG_QUERY constant; datname binds
    cursor = await connection.execute(CATALOG_QUERY + " AND d.datname = %s", (tenant,))
    row = await cursor.fetchone()
    return read_catalog(*row) if row is not None else None


@asynccontextmanager
async def provisioning_lock(connection: psycopg.AsyncConnection, tenant: str) -> AsyncIterator[None]:
    # Explicit maintenance connections never consume managed business admission.
    key = int.from_bytes(hashlib.sha256(f"agentflow:provision:{tenant}".encode()).digest()[:8], signed=True)
    cursor = await connection.execute("SELECT pg_try_advisory_lock(%s)", (key,))
    row = await cursor.fetchone()
    if row is None or not row[0]:
        raise ProvisioningBusy("Tenant provisioning is already in progress; retry after the active attempt finishes")
    try:
        yield
    finally:
        await connection.execute("SELECT pg_advisory_unlock(%s)", (key,))
