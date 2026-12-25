"""Disposable PostgreSQL tenant boundary for guardrail integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import uuid

from sqlalchemy.engine import make_url

from agentflow_core.database.connection import (
    _tenant_database_registry,
    get_database,
    tenant_context,
)
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.observability.enhanced_logger import get_logger
from tests.fixtures.prerequisites import require_env
from tests.fixtures.session_database import clone_migrated_tenant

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
    require_env("DATABASE_URL", "guardrail tests provision a disposable PostgreSQL tenant database")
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
        await clone_migrated_tenant(tenant)
        await provisioner.initialize_model_defaults(tenant)
        await provisioner.seed_default_data(tenant)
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
