"""PostgreSQL prerequisites and isolated tenant fixtures for integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.database.connection import (
    _tenant_database_registry,
    get_current_tenant,
    get_database,
    set_current_tenant,
    tenant_context,
)
from framework.database.tenant_provisioning import TenantProvisioner

_PROCESSING_TENANT_PREFIX = "processing-test-"


@pytest_asyncio.fixture
async def source_kb(processing_tenant):
    """A real KB and vector store shared by custody and ingestion regression tests."""
    from framework.database.connection import get_async_session
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = KnowledgeBase(
        name=f"source-custody-{uuid.uuid4()}", description="Owned custody fixture", tenant=processing_tenant
    )
    await kb.save_to_database()
    database = kb.vector_db
    await database._bootstrap()
    try:
        yield kb, database
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM knowledge_bases WHERE id = :id"), {"id": uuid.UUID(kb.id)})
            await session.commit()
        await database.close()


@pytest_asyncio.fixture
async def funded_processing_tenant(processing_tenant, monkeypatch):
    """Real admission for provider tests; the owning processing DB is disposable."""
    from config import settings as config
    from framework.budget import funder_runtime
    from framework.budget.context import BudgetContext, BudgetSubject
    from framework.budget.funder_authority import FunderFence, FunderRedisAuthority
    from framework.budget.funder_rebuild import initialize_funder
    from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key
    from framework.budget.user_reconciliation import reconcile_users
    from framework.budget.user_redis import UserCounter

    context = BudgetContext(
        provider="default",
        funder_subject=BudgetSubject(provider="default", subject_type="tenant", subject_id=uuid.uuid4().hex),
    )
    fence = FunderFence(
        TenantShardIdentity.from_tenant_database(
            environment=config.settings.ENVIRONMENT, tenant_database=processing_tenant
        ),
        canonical_budget_subject_key(context),
        datetime.now(timezone.utc).date().replace(day=1),
        uuid.uuid4(),
        "a" * 64,
        Decimal("1000"),
    )
    url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    async with FunderRedisAuthority.connect(url) as authority:
        db = await get_database()
        await initialize_funder(db.async_session_factory, authority, fence, actor="test", reason="provider integration")
        # The deployed worker initializes both projections before enforced
        # traffic. Exercise that real baseline, not a synthetic zero counter.
        assert await reconcile_users(
            db.async_session_factory,
            authority,
            tenant_id=processing_tenant,
            shard=fence.shard,
            period_start=fence.period_start,
        )
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        try:
            yield context, fence, authority
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)
            user_prefix = UserCounter(fence.shard, fence.period_start, "baseline").prefix
            user_keys = [key async for key in authority.redis.scan_iter(match=user_prefix + ":*")]
            if user_keys:
                await authority.redis.delete(*user_keys)
            # Immutable attempts and audits survive until the fixture drops the
            # entire disposable processing database; no financial history reset.


_MISSING_DATABASE_PREREQUISITE = (
    "Prerequisite missing: this test runs against a live PostgreSQL tenant database, so it needs "
    "both DATABASE_URL and TENANT. Not set: {missing}. Start Postgres (CI uses pgvector/pgvector:pg16 "
    "— see .github/workflows/ci.yml), then run "
    "`DATABASE_URL=postgresql+asyncpg://<user>:<pass>@<host>:<port>/<db> TENANT=<tenant> "
    "uv run alembic upgrade head` before re-running the integration gate."
)


@pytest.fixture
def requires_database() -> Iterator[str]:
    """Declare the live-Postgres prerequisite, and bind the tenant the test writes through.

    Two things this makes explicit that were previously ambient. First, without
    ``DATABASE_URL`` the first ``get_database()`` call raises a bare
    ``RuntimeError: DATABASE_URL environment variable is required but not set.``
    from deep inside the connection layer, which reads like a product bug rather
    than a missing prerequisite. Second, tenant-scoped writes need a bound tenant
    contextvar; ``tests/component/conftest.py`` supplies one autouse for every
    component test, so tests written there inherit it invisibly and break when
    read or moved anywhere else.

    This fails and never skips: per ``.cursor/rules/05-testing-and-ops.mdc`` a
    selected test either executes its contract or fails prerequisite setup.
    """
    missing = [name for name in ("DATABASE_URL", "TENANT") if not os.getenv(name)]
    if missing:
        pytest.fail(_MISSING_DATABASE_PREREQUISITE.format(missing=", ".join(missing)))

    previous_tenant = get_current_tenant()
    set_current_tenant(os.environ["TENANT"])
    try:
        yield os.environ["DATABASE_URL"]
    finally:
        set_current_tenant(previous_tenant)


@asynccontextmanager
async def _disposable_tenant() -> AsyncIterator[str]:
    """Create a migrated database that cannot alias a configured tenant, then drop it."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Disposable-tenant integration tests require DATABASE_URL")

    tenant = f"{_PROCESSING_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    provisioner = TenantProvisioner()
    created = False
    try:
        created = await provisioner.create_database(tenant)
        if not created:
            raise RuntimeError(f"Disposable processing database already exists: {tenant}")
        await provisioner.run_migrations(tenant)
        yield tenant
    finally:
        if created:
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            if not result.database_dropped:
                raise RuntimeError(f"Disposable processing database was not dropped: {tenant}")


@asynccontextmanager
async def _bound_tenant(tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """Bind a test to a generated database and verify the live connection."""
    monkeypatch.setenv("TENANT", tenant)
    async with tenant_context(tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            current_database = await session.scalar(sa.text("SELECT current_database()"))
        if current_database != tenant:
            raise RuntimeError(
                f"Refusing disposable-tenant write: expected {tenant!r}, connected to {current_database!r}"
            )
        yield tenant


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_processing_tenant() -> AsyncIterator[str]:
    """A migrated database that holds no system agents; its tests own every row they create."""
    async with _disposable_tenant() as tenant:
        yield tenant


@pytest_asyncio.fixture
async def processing_tenant(
    disposable_processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    async with _bound_tenant(disposable_processing_tenant, monkeypatch) as tenant:
        yield tenant


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_bootstrapped_tenant() -> AsyncIterator[str]:
    """A separate migrated database for tests that run real tenant bootstrap.

    Bootstrap seeds the system agents, which ``processing_tenant`` tests create
    themselves, so the two kinds of test never share a database.
    """
    async with _disposable_tenant() as tenant:
        yield tenant


@pytest_asyncio.fixture
async def bootstrapped_tenant(
    disposable_bootstrapped_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    async with _bound_tenant(disposable_bootstrapped_tenant, monkeypatch) as tenant:
        yield tenant
