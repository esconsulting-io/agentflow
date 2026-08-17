"""Disposable PostgreSQL tenant boundary for guardrail integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import os
import uuid

import pytest
from sqlalchemy.engine import make_url

from framework.database.connection import (
    _tenant_database_registry,
    get_database,
    tenant_context,
)
from framework.database.tenant_provisioning import TenantProvisioner
from framework.logging.enhanced_logger import get_logger

_TENANT_PREFIX = "guardrail-test-"
logger = get_logger()


def _configured_database_name(db: object) -> str | None:
    config = getattr(db, "config", None)
    connection_string = getattr(config, "connection_string", None)
    if not isinstance(connection_string, str):
        return None
    return make_url(connection_string).database


@asynccontextmanager
async def disposable_guardrail_tenant(label: str) -> AsyncIterator[tuple[str, object]]:
    """Provision, bind, verify, and always drop a guardrail-only test tenant.

    The generated database name is the environment guard: this helper will not
    enter a test body unless the ContextVar and SQLAlchemy connection both point
    at the same random ``guardrail-test-*`` database. A leaked process can leave
    a disposable database behind, but it cannot mutate a configured tenant.
    """
    if not os.getenv("DATABASE_URL"):
        pytest.skip("DATABASE_URL required")
    safe_label = "".join(character for character in label.lower() if character.isalnum() or character == "-")
    tenant = f"{_TENANT_PREFIX}{safe_label[:20]}-{uuid.uuid4().hex[:10]}"
    if not tenant.startswith(_TENANT_PREFIX):
        raise RuntimeError(f"Refusing unsafe guardrail integration tenant: {tenant!r}")

    provisioner = TenantProvisioner()
    logger.info(
        "Provisioning disposable guardrail test tenant",
        event="tests.guardrails.tenant.provisioning",
        data={"tenant": tenant, "database_host": provisioner.host},
    )
    try:
        result = await provisioner.provision_tenant(
            tenant,
            run_migrations=True,
            seed_data=True,
            provision_s3_bucket=False,
        )
        if result["errors"]:
            raise RuntimeError(f"Failed to provision guardrail test tenant {tenant!r}: {result['errors']}")
        async with tenant_context(tenant):
            db = await get_database()
            configured_database = _configured_database_name(db)
            if configured_database != tenant:
                raise RuntimeError(
                    "Refusing guardrail integration write: "
                    f"tenant context is {tenant!r}, database is {configured_database!r}"
                )
            yield tenant, db
    finally:
        entry = _tenant_database_registry.detach_for_testing(tenant)
        if entry is not None:
            with suppress(Exception):
                await entry.close()
        with suppress(Exception):
            await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
