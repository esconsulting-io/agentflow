"""Real tenant databases prove initialization, preservation, rollback and locking."""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.budget.active_policy import get_active_budget_policy_in_session
from agentflow_core.budget.contributions import (
    register_budget_policy_template_default,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from agentflow_core.budget.policy import BudgetPolicyDocument
from agentflow_core.budget.policy_initialization import (
    BudgetPolicyInitializationConflict,
    initialize_budget_policies_in_session,
)
from agentflow_core.budget.policy_store import append_budget_policy_version_in_session, ensure_budget_policy_in_session
from agentflow_core.database.connection import tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from tests.fixtures.session_database import clone_migrated_tenant

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def tenant_databases():
    url = os.environ.get("BUDGET_TEST_DATABASE_URL")
    if not url:
        pytest.fail("BUDGET_TEST_DATABASE_URL must point to disposable PostgreSQL")
    # Use the explicit test server only; never inherit customer connection settings.
    from sqlalchemy.engine import make_url

    target = make_url(url)
    provisioner = TenantProvisioner()
    provisioner.host, provisioner.port = target.host, target.port or 5432
    provisioner.username, provisioner.password = target.username, target.password
    databases = []
    try:
        for _ in range(2):
            name = f"policy-init-{uuid.uuid4().hex[:12]}"
            await clone_migrated_tenant(name)
            databases.append((name, None))
            engine = create_async_engine(provisioner._get_tenant_connection_string(name), poolclass=NullPool)
            databases[-1] = (name, engine)
        yield [(name, async_sessionmaker(engine, expire_on_commit=False)) for name, engine in databases]
    finally:
        for name, engine in reversed(databases):
            if engine is not None:
                await engine.dispose()
            await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


def template():
    return f"test-{uuid.uuid4().hex}"


async def initialize(sessions, defaults):
    async with sessions() as session:
        result = await initialize_budget_policies_in_session(session, defaults)
        await session.commit()
        return [item.status for item in result]


# Other catalog owners are outside this policy test. The real bootstrap still runs every other step: the tenant
# database check, budget policies, platform keys and the memory re-embed queue.
_OTHER_CATALOG_STEPS = {
    "code definitions": AsyncMock(),
    "system agents": AsyncMock(return_value=0),
    "relationships": AsyncMock(return_value=0),
    "tools": AsyncMock(return_value=0),
    "resource catalog": AsyncMock(return_value=(0, 0)),
    "knowledge bases": AsyncMock(return_value={"kbs_upserted": 0, "skipped_locked": 0}),
    "guardrails": AsyncMock(return_value=0),
    "sub-agent counts": AsyncMock(return_value=0),
    "prompt snapshots": AsyncMock(return_value=0),
    "scheduled jobs": AsyncMock(return_value=0),
    tenant_bootstrap.RESERVED_NAME_REPORT_STEP: AsyncMock(return_value=0),
}


async def bootstrap(name, sessions):
    async with tenant_context(name):
        return await tenant_bootstrap.bootstrap_tenant(
            SimpleNamespace(async_session_factory=sessions), step_overrides=_OTHER_CATALOG_STEPS
        )


async def test_bootstrap_persists_extension_policies_without_redis(tenant_databases, monkeypatch):
    name, sessions = tenant_databases[0]
    policy_id = template()
    original = snapshot_budget_contributions()
    register_budget_policy_template_default(policy_id, BudgetPolicyDocument(monthly_cap_usd="47"))
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1")
    try:
        await bootstrap(name, sessions)
        async with sessions() as session:
            before = await get_active_budget_policy_in_session(session, policy_id=policy_id)
        await bootstrap(name, sessions)
        async with sessions() as session:
            after = await get_active_budget_policy_in_session(session, policy_id=policy_id)
        assert after == before
        assert after.document.monthly_cap_usd == 47
        assert after.version == 1
        async with sessions() as session:
            await session.execute(text("DELETE FROM budget_policy_active WHERE policy_id=:id"), {"id": policy_id})
            await session.commit()
        with pytest.raises(tenant_bootstrap.TenantBootstrapError, match="failed at step 'budget policies'"):
            await bootstrap(name, sessions)
        other_name, other_sessions = tenant_databases[1]
        await bootstrap(other_name, other_sessions)
        async with other_sessions() as session:
            assert (await get_active_budget_policy_in_session(session, policy_id=policy_id)).version == 1
    finally:
        restore_budget_contributions(original)


async def test_preserves_custom_version_and_initializes_new_builtin_from_declared_default(tenant_databases):
    name, sessions = tenant_databases[0]
    policy_id = template()
    async with tenant_context(name), sessions() as session:
        await ensure_budget_policy_in_session(
            session, policy_id=policy_id, default_document=BudgetPolicyDocument(monthly_cap_usd="10")
        )
        expected = await append_budget_policy_version_in_session(
            session,
            policy_id=policy_id,
            document=BudgetPolicyDocument(monthly_cap_usd="37"),
            expected_lock_version=1,
            updated_by_user_id="test",
        )
        await session.commit()
    assert await initialize(sessions, ((policy_id, BudgetPolicyDocument(monthly_cap_usd="999")),)) == ["existing"]
    async with sessions() as session:
        assert await get_active_budget_policy_in_session(session, policy_id=policy_id) == expected
    # The separate fresh tenant owns this built-in setup, including migration seeds.
    _, other = tenant_databases[1]
    async with other() as session:
        await session.execute(text("DELETE FROM budget_policy_active WHERE policy_id='default'"))
        await session.execute(text("DELETE FROM budget_policy_versions WHERE policy_id='default'"))
        await session.commit()
    assert await initialize(other, (("default", BudgetPolicyDocument(monthly_cap_usd="999")),)) == ["created"]
    async with other() as session:
        assert (await get_active_budget_policy_in_session(session, policy_id="default")).document.monthly_cap_usd == 999


@pytest.mark.parametrize("evidence", ["version", "authority", "digest"])
async def test_conflicts_roll_back_all_templates(tenant_databases, evidence):
    _, sessions = tenant_databases[0]
    missing, conflict = "a-" + template(), "z-" + template()
    document = BudgetPolicyDocument(monthly_cap_usd="10")
    async with sessions() as session:
        if evidence in {"version", "digest"}:
            await ensure_budget_policy_in_session(session, policy_id=conflict, default_document=document)
            if evidence == "version":
                await session.execute(text("DELETE FROM budget_policy_active WHERE policy_id=:id"), {"id": conflict})
            else:
                # Corrupt the stored digest to model retained inconsistent evidence.
                await session.execute(
                    text("UPDATE budget_policy_versions SET policy_digest=:digest WHERE policy_id=:id"),
                    {"id": conflict, "digest": "0" * 64},
                )
        else:
            await session.execute(
                text("""INSERT INTO funder_authorities
                (subject_key,period_start,tenant_name,environment,shard_key,generation,policy_digest,cap_usd,status,policy_template_id)
                VALUES (:key,'2026-01-01','test','test',:key,:generation,:key,10,'retired',:id)"""),
                {"key": uuid.uuid4().hex * 2, "generation": uuid.uuid4(), "id": conflict},
            )
        await session.commit()
    async with sessions() as session:
        with pytest.raises(BudgetPolicyInitializationConflict):
            await initialize_budget_policies_in_session(session, ((missing, document), (conflict, document)))
        await session.rollback()
    async with sessions() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM budget_policy_versions WHERE policy_id=:id"), {"id": missing}
            )
            == 0
        )


async def test_concurrent_initializers_recheck_after_commit(tenant_databases):
    _, sessions = tenant_databases[0]
    defaults = ((template(), BudgetPolicyDocument(monthly_cap_usd="25")),)
    started = asyncio.get_running_loop().create_future()
    async with sessions() as first:
        assert [r.status for r in await initialize_budget_policies_in_session(first, defaults)] == ["created"]

        async def contender():
            async with sessions() as session:
                started.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
                result = await initialize_budget_policies_in_session(session, defaults)
                await session.commit()
                return [item.status for item in result]

        task = asyncio.create_task(contender())
        pid = await started
        try:
            async with sessions() as observer, asyncio.timeout(5):
                while not await observer.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}):
                    if task.done():
                        pytest.fail("Concurrent initializer did not wait for the owning transaction")
            await first.commit()
            assert await task == ["existing"]
        finally:
            await first.rollback()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with sessions() as session:
        assert (
            await session.scalar(
                text("SELECT count(*) FROM budget_policy_versions WHERE policy_id=:id"), {"id": defaults[0][0]}
            )
            == 1
        )


async def test_caller_rollback_and_tenant_isolation(tenant_databases):
    _, first = tenant_databases[0]
    _, second = tenant_databases[1]
    policy_id = template()
    async with first() as session:
        await initialize_budget_policies_in_session(session, ((policy_id, BudgetPolicyDocument(monthly_cap_usd="5")),))
        await session.rollback()
    assert await initialize(second, ((policy_id, BudgetPolicyDocument(monthly_cap_usd="90")),)) == ["created"]
    assert await initialize(first, ((policy_id, BudgetPolicyDocument(monthly_cap_usd="5")),)) == ["created"]
    for sessions, cap in ((first, 5), (second, 90)):
        async with sessions() as session:
            assert (
                await get_active_budget_policy_in_session(session, policy_id=policy_id)
            ).document.monthly_cap_usd == cap


async def test_existing_template_reads_are_batched(tenant_databases):
    _, sessions = tenant_databases[0]
    defaults = tuple((template(), BudgetPolicyDocument(monthly_cap_usd="10")) for _ in range(12))
    await initialize(sessions, defaults)
    counts = []
    for snapshot in (defaults[:1], defaults):
        statements = []
        async with sessions() as session:
            connection = await session.connection()

            def record(_conn, _cursor, statement, _parameters, _context, _executemany, statements=statements):
                statements.append(statement)

            event.listen(connection.sync_connection, "before_cursor_execute", record)
            try:
                assert [r.status for r in await initialize_budget_policies_in_session(session, snapshot)] == [
                    "existing"
                ] * len(snapshot)
            finally:
                event.remove(connection.sync_connection, "before_cursor_execute", record)
        counts.append(len(statements))
    assert counts == [2, 2]
