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

from framework.bootstrap import tenant_bootstrap
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_initialization import (
    BudgetPolicyInitializationConflict,
    initialize_budget_policies_in_session,
)
from framework.budget.policy_store import (
    append_budget_policy_version_in_session,
    ensure_budget_policy_in_session,
    get_active_budget_policy_in_session,
)
from framework.database.connection import tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.extensions.budget_context import (
    register_budget_policy_template_default,
    restore_budget_contributions,
    snapshot_budget_contributions,
)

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
            await provisioner.create_database(name)
            databases.append((name, None))
            await provisioner.run_migrations(name)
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


async def test_bootstrap_persists_extension_policies_without_redis(tenant_databases, monkeypatch):
    name, sessions = tenant_databases[0]
    policy_id = template()
    original = snapshot_budget_contributions()
    register_budget_policy_template_default(policy_id, BudgetPolicyDocument(monthly_cap_usd="47"))
    # Other catalog owners are outside this policy test; leave the real bootstrap,
    # policy step, session, transaction and provisioner seed entry point intact.
    for method in (
        "_upsert_system_agents",
        "_delete_orphaned_system_agents",
        "_report_reserved_attribution_name_collisions",
        "_sync_relationships",
        "_sync_tenant_tools",
        "_sync_guardrail_catalog",
        "_sync_sub_agent_counts",
        "_sync_prompt_defaults",
        "_seed_scheduled_jobs",
    ):
        monkeypatch.setattr(tenant_bootstrap, method, AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_resource_catalog", AsyncMock(return_value=(0, 0)))
    monkeypatch.setattr(tenant_bootstrap, "load_tenant_system_kb_specs", AsyncMock(return_value=[]))
    monkeypatch.setattr("framework.knowledge.system_kbs.sync_system_kb_catalog", AsyncMock(return_value={}))
    monkeypatch.setattr(tenant_bootstrap.AgentFactory, "ensure_implementations_registered", lambda: None)
    monkeypatch.setattr("framework.extensions.load_configured_extensions", lambda: None)
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=SimpleNamespace(async_session_factory=sessions)),
    )
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1")
    try:
        provisioner = TenantProvisioner()
        await provisioner.seed_default_data(name)
        async with sessions() as session:
            before = await get_active_budget_policy_in_session(session, policy_id=policy_id)
        await provisioner.seed_default_data(name)
        async with sessions() as session:
            after = await get_active_budget_policy_in_session(session, policy_id=policy_id)
        assert after == before
        assert after.document.monthly_cap_usd == 47
        assert after.version == 1
        async with sessions() as session:
            await session.execute(text("DELETE FROM budget_policy_active WHERE policy_id=:id"), {"id": policy_id})
            await session.commit()
        with pytest.raises(tenant_bootstrap.TenantBootstrapError, match="Budget policy initialization failed"):
            await provisioner.seed_default_data(name)
        other_name, other_sessions = tenant_databases[1]
        monkeypatch.setattr(
            "framework.database.connection.get_database",
            AsyncMock(return_value=SimpleNamespace(async_session_factory=other_sessions)),
        )
        await provisioner.seed_default_data(other_name)
        async with other_sessions() as session:
            assert (await get_active_budget_policy_in_session(session, policy_id=policy_id)).version == 1
    finally:
        restore_budget_contributions(original)


async def test_preserves_custom_version_and_saved_builtin_cap(tenant_databases):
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
        await session.execute(
            text(
                "INSERT INTO tenant_config (id, monthly_budget_usd) "
                "VALUES ('00000000-0000-0000-0000-000000000001', 83) "
                "ON CONFLICT(id) DO UPDATE SET monthly_budget_usd=83"
            )
        )
        await session.commit()
    assert await initialize(other, (("default", BudgetPolicyDocument(monthly_cap_usd="999")),)) == ["created"]
    async with other() as session:
        assert (await get_active_budget_policy_in_session(session, policy_id="default")).document.monthly_cap_usd == 83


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
