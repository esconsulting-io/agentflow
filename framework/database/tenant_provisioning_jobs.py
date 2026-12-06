"""Opt-in control-plane queue in existing database-owned provisioning receipts."""

import asyncio
from dataclasses import dataclass
from uuid import UUID, uuid4

from framework.database.tenant_catalog import CATALOG_MARKER, CATALOG_QUERY, read_catalog
from framework.database.tenant_provisioning import TenantProvisioner
from framework.database.tenant_provisioning_state import (
    ProvisioningBusy,
    catalog_settings,
    read_receipt,
    write_receipt,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()
OPTIONS = ("run_migrations", "seed_data", "provision_s3_bucket")


def operation(receipt: dict | None) -> dict | None:
    value = receipt.get("operation") if receipt is not None else None
    if value is None:
        return None
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("id"), str)
        or value.get("status") not in {"queued", "running", "failed", "completed"}
        or not isinstance(value.get("options"), dict)
        or set(value["options"]) != set(OPTIONS)
        or any(type(value["options"][key]) is not bool for key in OPTIONS)
        or type(value.get("database_created")) is not bool
    ):
        raise RuntimeError("Invalid provisioning operation receipt")
    try:
        if str(UUID(value["id"])) != value["id"]:
            raise ValueError("Noncanonical operation identity")
    except ValueError:
        raise RuntimeError("Invalid provisioning operation receipt") from None
    if (
        type(value.get("attempts", 0)) is not int
        or value.get("attempts", 0) < 0
        or (value["status"] == "completed" and not isinstance(value.get("result"), dict))
    ):
        raise RuntimeError("Invalid provisioning operation receipt")
    return value


async def enqueue_provisioning(provisioner: TenantProvisioner, tenant: str, options: dict[str, bool]) -> dict:
    tenant = provisioner._tenant_resource_name(tenant)
    if set(options) != set(OPTIONS) or any(type(value) is not bool for value in options.values()):
        raise ValueError("Provisioning options must be exact booleans")
    # A running worker holds the lifecycle lock; matching admissions may still read its durable ticket.
    probe = await provisioner._connect_admin_database()
    try:
        current = operation(read_receipt(await catalog_settings(probe, tenant)))
    finally:
        await probe.close()
    if current is not None and current["status"] in {"queued", "running"}:
        if current["options"] != options:
            raise ProvisioningBusy("A different provisioning operation is pending for this tenant")
        return {"tenant": tenant, "operation_id": current["id"], "status": current["status"]}
    async with provisioner._provisioning_session(tenant) as maintenance:
        created = await provisioner.create_database(tenant)
        catalog = await catalog_settings(maintenance, tenant)
        async with provisioner._catalog_session(tenant) as connection:
            receipt = read_receipt(catalog)
            if receipt is None:
                receipt = {"version": 1, "model_defaults_pending": created}
            current = operation(receipt)
            if current is not None:
                if current["options"] == options:
                    if current["status"] == "failed":
                        current["status"] = "queued"
                        current.pop("error_code", None)
                        receipt["phase"] = "queued"
                        await write_receipt(connection, tenant, receipt)
                    return {"tenant": tenant, "operation_id": current["id"], "status": current["status"]}
                if current["status"] != "completed":
                    raise ProvisioningBusy("A different provisioning operation is pending for this tenant")
            current = {"id": str(uuid4()), "status": "queued", "options": options, "database_created": created}
            receipt.update(phase="queued", operation=current)
            await write_receipt(connection, tenant, receipt)
            return {"tenant": tenant, "operation_id": current["id"], "status": "queued"}


async def provisioning_operation_status(provisioner: TenantProvisioner, tenant: str) -> dict:
    tenant = provisioner._tenant_resource_name(tenant)
    connection = await provisioner._connect_admin_database()
    try:
        settings = await catalog_settings(connection, tenant)
        receipt = read_receipt(settings) if settings is not None else None
        current = operation(receipt)
    finally:
        await connection.close()
    if current is None or receipt is None:
        raise LookupError("No asynchronous provisioning operation exists for this tenant")
    return {
        "tenant": tenant,
        "operation_id": current["id"],
        "status": current["status"],
        "phase": receipt["phase"],
        "error_code": current.get("error_code"),
        "result": current.get("result") if current["status"] == "completed" else None,
    }


@dataclass(frozen=True)
class ProvisioningPage:
    pending: tuple[tuple[str, str, dict[str, bool]], ...]
    next_cursor: str | None


async def discover_provisioning_page(
    provisioner: TenantProvisioner, *, after: str = "", limit: int = 100
) -> ProvisioningPage:
    """One admin catalog query; polling never opens connections in tenant databases."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Provisioning discovery limit must be between 1 and 100")
    connection = await provisioner._connect_admin_database()
    try:
        cursor = await connection.execute(
            CATALOG_QUERY  # noqa: S608  # QRY-5: CATALOG_QUERY module constant; values are %s params
            + """
            AND d.datname>%s
              AND (EXISTS(SELECT 1 FROM unnest(s.setconfig) item WHERE item LIKE 'agentflow.provisioning=%%')
                   OR strpos(COALESCE(pg_catalog.shobj_description(d.oid, 'pg_database'), ''), %s)>0)
            ORDER BY d.datname LIMIT %s
        """,
            (after, CATALOG_MARKER, limit),
        )
        rows = await cursor.fetchall()
    finally:
        await connection.close()
    pending = []
    for tenant, settings, comment in rows:
        try:
            if provisioner._tenant_resource_name(tenant) != tenant:
                raise ValueError("Provisioning catalog identity must be canonical")
            current = operation(read_receipt(read_catalog(tenant, settings, comment)))
            if current is not None and current["status"] in {"queued", "running"}:
                pending.append((tenant, current["id"], current["options"]))
        except (ValueError, RuntimeError) as error:
            logger.error(
                "Provisioning receipt needs operator review",
                event="tenant.provisioning.invalid_receipt",
                data={"tenant": tenant, "error_type": type(error).__name__},
            )
    return ProvisioningPage(tuple(pending), rows[-1][0] if len(rows) == limit else None)


async def process_provisioning_page(provisioner: TenantProvisioner, *, after: str = "", limit: int = 100) -> str | None:
    page = await discover_provisioning_page(provisioner, after=after, limit=limit)
    for tenant, identity, options in page.pending:
        try:
            await provisioner.provision_tenant(tenant, **options, operation_id=identity)
        except ProvisioningBusy:
            continue  # Another live worker owns the session lock; hard death releases it for retry.
        except Exception as error:  # noqa: BLE001 - failed tenant receipt must not stop other control-plane work
            logger.error(
                "Provisioning operation failed",
                event="tenant.provisioning.failed",
                data={"tenant": tenant, "operation_id": identity, "error_type": type(error).__name__},
            )
    return page.next_cursor


async def run_tenant_provisioning_worker() -> None:
    cursor = ""
    while True:
        try:
            cursor = await process_provisioning_page(TenantProvisioner(), after=cursor) or ""
        except Exception as error:  # noqa: BLE001 - outages preserve queued GUCs for a subsequent catalog poll
            logger.error(
                "Provisioning catalog poll failed",
                event="tenant.provisioning.poll_failed",
                data={"error_type": type(error).__name__},
            )
        await asyncio.sleep(5)


if __name__ == "__main__":
    from config.settings import settings

    if not settings.AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED:
        raise SystemExit("Explicitly enable AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED for the operator worker")
    asyncio.run(run_tenant_provisioning_worker())
