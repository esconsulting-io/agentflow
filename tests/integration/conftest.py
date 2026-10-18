"""PostgreSQL prerequisites and isolated tenant fixtures for integration tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from framework.database.connection import (
    _tenant_database_registry,
    get_current_tenant,
    get_database,
    set_current_tenant,
    tenant_context,
)
from framework.database.tenant_provisioning import TenantProvisioner

_PROCESSING_TENANT_PREFIX = "processing-test-"
_MODEL_POLICY_COLUMNS = "llm_disabled_providers, llm_enabled_models, llm_disabled_models"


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
    from framework.budget.run_budget import RunCounter
    from framework.budget.user_reconciliation import reconcile_runs, reconcile_users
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
        assert await reconcile_runs(db.async_session_factory, authority, tenant_id=processing_tenant, shard=fence.shard)
        monkeypatch.setattr(funder_runtime, "_authority", authority)
        try:
            yield context, fence, authority
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)
            user_prefix = UserCounter(fence.shard, fence.period_start, "baseline").prefix
            user_keys = [key async for key in authority.redis.scan_iter(match=user_prefix + ":*")]
            run_prefix = RunCounter(fence.shard, "baseline").prefix
            user_keys += [key async for key in authority.redis.scan_iter(match=run_prefix + ":*")]
            if user_keys:
                await authority.redis.delete(*user_keys)
            # Immutable attempts and audits survive until the fixture drops the
            # entire disposable processing database; no financial history reset.


_MISSING_DATABASE_PREREQUISITE = (
    "Prerequisite missing: this test runs against PostgreSQL, so DATABASE_URL must locate a server "
    "(CI uses pgvector/pgvector:pg16 - see .github/workflows/ci.yml). The test session creates, migrates, "
    "and drops its own database there (tests/fixtures/session_database.py)."
)


@pytest.fixture
def requires_database() -> Iterator[str]:
    """Declare the Postgres prerequisite, and bind the session tenant the test writes through.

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
    if not os.getenv("DATABASE_URL"):
        pytest.fail(_MISSING_DATABASE_PREREQUISITE)

    previous_tenant = get_current_tenant()
    set_current_tenant(os.environ["TENANT"])
    try:
        yield os.environ["DATABASE_URL"]
    finally:
        set_current_tenant(previous_tenant)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def disposable_processing_tenant() -> AsyncIterator[str]:
    """Create a migrated database that cannot alias a configured tenant."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("Ownership integration tests require DATABASE_URL")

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


@pytest_asyncio.fixture
async def processing_tenant(
    disposable_processing_tenant: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[str]:
    """Bind a test to the generated database and verify the live connection."""
    monkeypatch.setenv("TENANT", disposable_processing_tenant)
    async with tenant_context(disposable_processing_tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            current_database = await session.scalar(sa.text("SELECT current_database()"))
            model_policy = (await session.execute(sa.text(f"SELECT {_MODEL_POLICY_COLUMNS} FROM tenant_config"))).one()
        if current_database != disposable_processing_tenant:
            raise RuntimeError(
                f"Refusing ownership test write: expected {disposable_processing_tenant!r}, "
                f"connected to {current_database!r}"
            )
        yield disposable_processing_tenant
        # Fault-injection tests can dispose the connection; reacquire the registered tenant database.
        db = await get_database()
        # The processing database outlives the test; a model policy one test narrows
        # must not refuse the models the next test's run creation checks.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE tenant_config SET llm_disabled_providers = :disabled_providers, "
                    "llm_enabled_models = :enabled_models, llm_disabled_models = :disabled_models"
                ).bindparams(
                    sa.bindparam("disabled_providers", type_=JSONB),
                    sa.bindparam("enabled_models", type_=JSONB),
                    sa.bindparam("disabled_models", type_=JSONB),
                ),
                dict(zip(("disabled_providers", "enabled_models", "disabled_models"), model_policy, strict=True)),
            )
