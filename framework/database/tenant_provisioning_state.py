"""Database-owned provisioning receipts; no separate installation database is required."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hashlib
import json
from typing import Any

import psycopg
from psycopg import sql

SETTING = "agentflow.provisioning"
PHASES = frozenset({"queued", "storage", "migrations", "model_defaults", "bootstrap", "registration", "complete"})


class ProvisioningBusy(RuntimeError):
    """Another operator or worker owns this tenant lifecycle operation."""


def read_receipt(settings: list[str]) -> dict[str, Any] | None:
    raw = next((value.removeprefix(f"{SETTING}=") for value in settings if value.startswith(f"{SETTING}=")), None)
    if raw is None:
        return None
    try:
        receipt = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("Invalid tenant provisioning receipt; operator review is required") from exc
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


def receipt_statement(tenant: str, receipt: dict[str, Any]) -> sql.Composed:
    return sql.SQL("ALTER DATABASE {} SET agentflow.provisioning TO {}").format(
        sql.Identifier(tenant), sql.Literal(json.dumps(receipt, sort_keys=True))
    )


async def catalog_settings(connection: psycopg.AsyncConnection, tenant: str) -> list[str] | None:
    cursor = await connection.execute(
        """SELECT COALESCE(s.setconfig, ARRAY[]::text[])
        FROM pg_catalog.pg_database d
        LEFT JOIN pg_catalog.pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0
        WHERE d.datname = %s AND NOT d.datistemplate AND d.datallowconn""",
        (tenant,),
    )
    row = await cursor.fetchone()
    return row[0] if row else None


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
