"""The normal worker must recover saved spend without pre-enrolling a budget."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import importlib
from unittest.mock import Mock
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.budget.funder_delivery import fence_from_row
from agentflow_core.budget.funder_runtime import load_runtime_fence
from agentflow_core.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.config import settings as config
from agentflow_core.llm import litellm_service as llm
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.workers import funder_recovery_worker as worker
from tests.fixtures.budget_contributions import restored_budget_contributions  # noqa: F401 - pytest fixture
from tests.integration.test_durable_attempt_evidence import upgrade_opening_ledger
from tests.integration.test_funder_enrollment import enrollment_stack, historical_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_incomplete_tenant_does_not_block_healthy_tenant(monkeypatch):
    from agentflow_core.database.connection import get_current_tenant, tenant_context

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    async with (
        enrollment_stack(monkeypatch) as (broken, _, _, _, authority),
        enrollment_stack(monkeypatch) as (healthy, _, _, _, _),
    ):
        async with broken() as session:
            await session.execute(sa.text("DELETE FROM budget_policy_active"))
            await session.commit()
        factories = {"es437-incomplete": broken, "es437-healthy": healthy}
        monkeypatch.setattr(worker, "get_async_session", lambda: factories[get_current_tenant()]())
        token = worker._authority.set(authority)

        async def run(tenant):
            async with tenant_context(tenant):
                return await worker.handle_funder_hourly_reconciliation(tenant, {})

        try:
            blocked, ready = await asyncio.gather(*(run(tenant) for tenant in factories))
            assert blocked["initialization"]["reason"] == "policy_inconsistent"
            assert blocked["initialization"]["ready"] is False
            assert ready["initialization"]["ready"] is True
            assert ready["initialization"]["tenant_name"] == "es437-healthy"
            async with broken() as session:
                assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            async with healthy() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
                assert row["tenant_name"] == "es437-healthy"
        finally:
            worker._authority.reset(token)
            async with healthy() as session:
                rows = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().all()
            for row in rows:
                keys = [key async for key in authority.redis.scan_iter(match=f"{fence_from_row(row).prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)


@pytest.mark.usefixtures("restored_budget_contributions")
@pytest.mark.parametrize("historical_spend", ["0", "0.63000001"])
async def test_worker_initializes_missing_registered_policy_before_enrollment(monkeypatch, historical_spend):
    from agentflow_core.budget import contributions as registry
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.policy import BudgetPolicyDocument
    from agentflow_core.workers.funder_recovery_worker import reconcile_missing_tenant_budget

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    template = "extension-" + uuid.uuid4().hex
    context = tenant_budget_context("budget-disposable").model_copy(update={"policy_template_id": template})
    registry.register_budget_policy_template_default(template, BudgetPolicyDocument(monthly_cap_usd="137"))
    from unittest.mock import AsyncMock

    from agentflow_core.budget import funder_enrollment

    monkeypatch.setattr(funder_enrollment, "resolve_budget_primary_context", AsyncMock(return_value=context))
    async with enrollment_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, fixture_fence, authority):
        if historical_spend != "0":
            await historical_event(
                sessions, replace(fixture_fence, subject_key=canonical_budget_subject_key(context)), historical_spend
            )
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        results = await asyncio.gather(
            reconcile_missing_tenant_budget(sessions, authority),
            reconcile_missing_tenant_budget(sessions, authority),
            return_exceptions=True,
        )
        assert "initialized" in results
        assert all(
            result in ("initialized", "existing") or isinstance(result, AuthorityUnavailable) for result in results
        )
        async with sessions() as session:
            row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            assert row["policy_template_id"] == template
            current = fence_from_row(row)
            before = await session.scalar(sa.text("SELECT to_jsonb(a) FROM funder_authorities a"))
        try:
            assert current.cap_usd == Decimal("137")
            assert (await authority.read(current)).settled_usd == Decimal(historical_spend)
            assert await reconcile_missing_tenant_budget(sessions, authority) == "existing"
            async with sessions() as session:
                assert await session.scalar(sa.text("SELECT to_jsonb(a) FROM funder_authorities a")) == before
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{current.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


@pytest.mark.parametrize("delivered", [False, True])
async def test_enrollment_preserves_authority_after_saved_cap_edit(monkeypatch, delivered):
    from agentflow_core.budget.funder_policy_changes import deliver_due_policy_changes
    from agentflow_core.budget.policy import BudgetPolicyDocument
    from agentflow_core.budget.policy_store import append_budget_policy_version_in_session
    from agentflow_core.workers.funder_recovery_worker import reconcile_missing_tenant_budget

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    async with enrollment_stack(monkeypatch) as (sessions, database, _, _, authority):
        assert await reconcile_missing_tenant_budget(sessions, authority) == "initialized"
        async with database.begin() as conn:

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    importlib.import_module("agentflow_core.migrations.versions.0214_budget_change_audit").upgrade()

            await conn.run_sync(upgrade)
        async with sessions() as session:
            policy = await append_budget_policy_version_in_session(
                session,
                policy_id="default",
                document=BudgetPolicyDocument(monthly_cap_usd=Decimal("500")),
                expected_lock_version=1,
                updated_by_user_id="qa",
            )
            await session.commit()
        if delivered:
            assert await deliver_due_policy_changes(sessions, authority) == {"applied": 1}
        async with sessions() as session:
            before = await session.scalar(sa.text("SELECT to_jsonb(a) FROM funder_authorities a"))
            assert before["policy_digest"] != policy.digest
        assert await reconcile_missing_tenant_budget(sessions, authority) == "existing"
        from agentflow_core.budget.initialization_status import inspect_budget_initialization

        status = await inspect_budget_initialization(
            sessions,
            context=tenant_budget_context("budget-disposable"),
            environment=config.settings.ENVIRONMENT,
            period_start=datetime.now(timezone.utc).date().replace(day=1),
            live_reader=authority.read,
        )
        assert status.ready is delivered
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT to_jsonb(a) FROM funder_authorities a")) == before
            current = fence_from_row(
                (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            )
        keys = [key async for key in authority.redis.scan_iter(match=f"{current.prefix}:*")]
        if keys:
            await authority.redis.delete(*keys)


@pytest.mark.parametrize("mismatch", ["cap", "policy", "retired", "shard", "override", "scope"])
async def test_existing_enrollment_still_rejects_real_identity_mismatch(monkeypatch, mismatch):
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.workers.funder_recovery_worker import reconcile_missing_tenant_budget

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    async with enrollment_stack(monkeypatch) as (sessions, _, _, _, authority):
        assert await reconcile_missing_tenant_budget(sessions, authority) == "initialized"
        async with sessions() as session:
            original = fence_from_row(
                (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            )
            mutations = {
                "cap": "cap_usd=99",
                "policy": "policy_template_id='other'",
                "retired": "status='retired'",
                "shard": "environment='other'",
                "override": "has_cap_override=true",
                "scope": "cap_scope_provider='other',cap_scope_type='account',cap_scope_id='other'",
            }
            await session.execute(sa.text("UPDATE funder_authorities SET " + mutations[mismatch]))
            await session.commit()
        try:
            with pytest.raises(AuthorityUnavailable):
                await reconcile_missing_tenant_budget(sessions, authority)
        finally:
            keys = [key async for key in authority.redis.scan_iter(match=f"{original.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize("legacy_phase", ["dispatchable", "unknown", "settled"])
async def test_worker_initializes_existing_spend_then_recovers_without_reset(monkeypatch, interrupted, legacy_phase):
    from agentflow_core.budget import funder_rebuild
    from agentflow_core.budget.provider_dispatch_attempt import record_provider_dispatch_unknown
    from tests.integration.test_durable_attempt_evidence import record
    from tests.integration.test_funder_admission import prepared

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "staging")
    async with enrollment_stack(monkeypatch, legacy_cutoff=False, opening_ledger=False) as (
        sessions,
        database,
        _,
        fence,
        authority,
    ):
        fence = replace(
            fence,
            shard=TenantShardIdentity.from_tenant_database(environment="staging", tenant_database="budget-disposable"),
            subject_key=canonical_budget_subject_key(tenant_budget_context("budget-disposable")),
        )
        await historical_event(sessions, fence, "0.630000001")
        # Populated deployments also have retained calls with no final usage.
        # Daily/hourly reporting works despite these; enrollment used to fail.
        historical_attempt = await prepared(tenant_budget_context("budget-disposable"), dispatchable=True)
        if legacy_phase == "unknown":
            await record_provider_dispatch_unknown(historical_attempt, reason="historical timeout")
        elif legacy_phase == "settled":
            from tests.integration.test_durable_attempt_evidence import defer_usage_projection

            defer_usage_projection(monkeypatch)
            await record(historical_attempt)
            # Reproduce terminal evidence whose usage receipt never persisted.
            async with sessions() as session:
                await session.execute(
                    sa.text(
                        "DELETE FROM persistence_outbox WHERE id IN "
                        "(SELECT outbox_id FROM persistence_outbox_llm_usage WHERE usage_event_key=:key)"
                    ),
                    {"key": historical_attempt.usage_event_key},
                )
                await session.commit()
        # Normal migration, not a separate activation/provisioning script.
        async with database.begin() as conn:

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)), migration_imports():
                    importlib.import_module(
                        "agentflow_core.migrations.versions.0227_reconciliation_recovery_role"
                    ).upgrade()

            await conn.run_sync(upgrade)
            await conn.run_sync(upgrade)

            def cutoff(sync):
                with Operations.context(MigrationContext.configure(sync)), migration_imports():
                    importlib.import_module("agentflow_core.migrations.versions.0231_legacy_attempt_cutoff").upgrade()

            await conn.run_sync(cutoff)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE llm_usage_events SET budget_subject_key=NULL"))
            await session.commit()
            before = await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u"))
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT attempt_id FROM legacy_attempt_cutoff")) == uuid.UUID(
                str(historical_attempt.attempt_id)
            )
        async with database.begin() as conn:
            await conn.run_sync(upgrade_opening_ledger)
        monkeypatch.setattr(worker, "get_async_session", sessions)
        token = worker._authority.set(authority)
        real_rebuild = funder_rebuild.rebuild_funder
        if interrupted:

            async def unavailable(*args, **kwargs):
                raise ConnectionError("Redis unavailable after durable enrollment")

            monkeypatch.setattr(funder_rebuild, "rebuild_funder", unavailable)
        try:
            first = await worker.handle_funder_hourly_reconciliation("budget-disposable", {})
            if interrupted:
                assert first["enrollment"] == "unavailable"
                monkeypatch.setattr(funder_rebuild, "rebuild_funder", real_rebuild)
                await worker.handle_funder_hourly_reconciliation("budget-disposable", {})
            else:
                assert first["enrollment"] == "initialized"
            async with sessions() as session:
                row = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            current = fence_from_row(row)
            assert (
                await load_runtime_fence(
                    sessions, context=tenant_budget_context("budget-disposable"), instant=datetime.now(timezone.utc)
                )
                == current
            )
            live = await authority.read(current)
            assert (live.settled_usd, live.reserved_usd, live.active_attempts) == (Decimal("0.63000001"), 0, 0)
            assert current.cap_usd == Decimal("100")
            results = await asyncio.gather(
                worker.handle_funder_hourly_reconciliation("budget-disposable", {}),
                worker.handle_funder_hourly_reconciliation("budget-disposable", {}),
            )
            assert [result["enrollment"] for result in results] == ["existing", "existing"]
            assert all(result["initialization"]["ready"] for result in results)
            async with sessions() as session:
                after = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
                assert fence_from_row(after) == current
                assert await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")) == before
            assert database.pool.checkedout() == 0
        finally:
            worker._authority.reset(token)
            keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
            if keys:
                await authority.redis.delete(*keys)


async def test_withdrawn_extension_funder_fails_closed_until_an_admin_reenrolls(monkeypatch):
    """F6: an extension that stops registering its funder must not hand the tenant a fresh core pool.

    Core used to resolve its built-in tenant context, and both the worker and
    the next chat enrolled a new $100 ``default`` funder with $0 settled: the
    extension's cap reset and spend split across funders.
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.endpoints import budget
    from agentflow_core.budget import funder_runtime
    from agentflow_core.budget.contributed_context import resolve_budget_primary_context
    from agentflow_core.budget.contributions import (
        register_budget_policy_template_default,
        register_budget_primary_context_provider,
        restore_budget_contributions,
        snapshot_budget_contributions,
    )
    from agentflow_core.budget.funder_authority import AuthorityUnavailable
    from agentflow_core.budget.policy import BudgetPolicyDocument
    from agentflow_core.budget.policy_store import (
        append_budget_policy_version_in_session,
        ensure_budget_policy_in_session,
    )
    from agentflow_core.plugins.budget_context import BudgetContext, BudgetSubject
    from agentflow_core.workers.funder_recovery_worker import reconcile_missing_tenant_budget
    from tests.fixtures.principals import authenticated_principal_fixture
    from tests.integration.test_funder_first_use import dispatch

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    monkeypatch.setattr(litellm_transport.litellm, "token_counter", lambda **_: 1000)
    tenant = BudgetSubject(provider="qa-funder", subjectType="tenant", subjectId="budget-disposable")
    extension = BudgetContext(
        provider="qa-funder",
        funderSubject=tenant,
        attributionSubject=tenant,
        policyTemplateId="qa-funder-tenant",
        enabledGuardrailKinds=(),
    )

    async def extension_context(*, principal, tenant_name, scope_path):
        return extension

    contributions = snapshot_budget_contributions()
    fences = []
    try:
        register_budget_primary_context_provider(extension_context)
        register_budget_policy_template_default(
            "qa-funder-tenant", BudgetPolicyDocument(monthly_cap_usd=Decimal("40"), user_budget_enabled=False)
        )
        async with enrollment_stack(monkeypatch) as (sessions, database, _, _, authority):
            try:
                monkeypatch.setattr(funder_runtime.funder_runtime, "authority", authority)
                async with sessions() as session:
                    assert (
                        await session.scalar(
                            sa.text("SELECT count(*) FROM budget_policy_active WHERE policy_id='qa-funder-tenant'")
                        )
                        == 0
                    )
                assert await dispatch(extension) is not None
                async with sessions() as session:
                    assert (
                        await session.scalar(
                            sa.text("SELECT count(*) FROM budget_policy_active WHERE policy_id='qa-funder-tenant'")
                        )
                        == 1
                    )
                fences.append(await load_runtime_fence(sessions, context=extension, instant=datetime.now(timezone.utc)))
                assert fences[0].cap_usd == Decimal("40")

                corrupt_policy_id = "qa-funder-tenant-retained-history"
                register_budget_policy_template_default(
                    corrupt_policy_id,
                    BudgetPolicyDocument(monthly_cap_usd=Decimal("40"), user_budget_enabled=False),
                )
                corrupt_subject = tenant.model_copy(update={"subject_id": f"budget-disposable-{uuid.uuid4().hex}"})
                corrupt_extension = extension.model_copy(
                    update={
                        "funder_subject": corrupt_subject,
                        "attribution_subject": corrupt_subject,
                        "policy_template_id": corrupt_policy_id,
                    }
                )
                async with database.begin() as conn:

                    def upgrade_audit(sync):
                        with Operations.context(MigrationContext.configure(sync)):
                            importlib.import_module(
                                "agentflow_core.migrations.versions.0214_budget_change_audit"
                            ).upgrade()

                    await conn.run_sync(upgrade_audit)
                async with sessions() as session:
                    await ensure_budget_policy_in_session(
                        session,
                        policy_id=corrupt_policy_id,
                        default_document=BudgetPolicyDocument(monthly_cap_usd=Decimal("40"), user_budget_enabled=False),
                    )
                    await append_budget_policy_version_in_session(
                        session,
                        policy_id=corrupt_policy_id,
                        document=BudgetPolicyDocument(monthly_cap_usd=Decimal("5"), user_budget_enabled=False),
                        expected_lock_version=1,
                        updated_by_user_id="qa-admin",
                    )
                    await session.execute(
                        sa.text("DELETE FROM budget_policy_active WHERE policy_id=:id"), {"id": corrupt_policy_id}
                    )
                    await session.commit()
                corrupt_subject_key = canonical_budget_subject_key(corrupt_extension)
                async with sessions() as session:
                    history_before = (
                        (
                            await session.execute(
                                sa.text("""SELECT to_jsonb(v) FROM budget_policy_versions v
                                WHERE policy_id=:id ORDER BY version"""),
                                {"id": corrupt_policy_id},
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(history_before) == 2
                    assert [Decimal(row["policy_document"]["monthly_cap_usd"]) for row in history_before] == [
                        Decimal("40"),
                        Decimal("5"),
                    ]
                    assert (
                        await session.scalar(
                            sa.text("SELECT to_jsonb(a) FROM budget_policy_active a WHERE policy_id=:id"),
                            {"id": corrupt_policy_id},
                        )
                        is None
                    )
                try:
                    with pytest.raises(
                        llm.BudgetEnforcementUnavailable, match="First-use budget initialization unavailable"
                    ):
                        await dispatch(corrupt_extension)
                finally:
                    async with sessions() as session:
                        row = (
                            (
                                await session.execute(
                                    sa.text("SELECT * FROM funder_authorities WHERE subject_key=:subject"),
                                    {"subject": corrupt_subject_key},
                                )
                            )
                            .mappings()
                            .one_or_none()
                        )
                    if row is not None:
                        keys = [key async for key in authority.redis.scan_iter(match=f"{fence_from_row(row).prefix}:*")]
                        if keys:
                            await authority.redis.delete(*keys)
                async with sessions() as session:
                    history_after = (
                        (
                            await session.execute(
                                sa.text("""SELECT to_jsonb(v) FROM budget_policy_versions v
                                WHERE policy_id=:id ORDER BY version"""),
                                {"id": corrupt_policy_id},
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert history_after == history_before
                    assert (
                        await session.scalar(
                            sa.text("SELECT to_jsonb(a) FROM budget_policy_active a WHERE policy_id=:id"),
                            {"id": corrupt_policy_id},
                        )
                        is None
                    )
                    assert (
                        await session.scalar(
                            sa.text("SELECT count(*) FROM funder_authorities WHERE subject_key=:subject"),
                            {"subject": corrupt_subject_key},
                        )
                        == 0
                    )

                restore_budget_contributions(contributions)
                principal = authenticated_principal_fixture(
                    user_id="qa-admin", tenant_name="budget-disposable", token_scopes=["agentflow:admin"]
                )
                core = await resolve_budget_primary_context(
                    principal=principal, tenant_name="budget-disposable", scope_path=None
                )
                logger = Mock()
                monkeypatch.setattr(funder_runtime, "get_logger", lambda: logger)
                with pytest.raises(AuthorityUnavailable):
                    await reconcile_missing_tenant_budget(sessions, authority)
                with pytest.raises(llm.BudgetEnforcementUnavailable):
                    await dispatch(core)
                async with sessions() as session:
                    assert (await session.scalars(sa.text("SELECT subject_key FROM funder_authorities"))).all() == [
                        fences[0].subject_key
                    ]
                    assert await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence")) == 1
                assert [call.kwargs["data"]["missing_provider"] for call in logger.error.call_args_list] == [
                    "qa-funder",
                    "qa-funder",
                ]

                app = FastAPI()
                app.include_router(budget.router)
                app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://qa") as client:
                    reenrolled = await client.post("/admin/budget/prepare")
                assert reenrolled.status_code == 200, reenrolled.text
                assert reenrolled.json()["primary_budget"]["subject"]["provider"] == "default"
                assert await dispatch(core) is not None
                fences.append(await load_runtime_fence(sessions, context=core, instant=datetime.now(timezone.utc)))
                assert fences[1].subject_key == canonical_budget_subject_key(tenant_budget_context("budget-disposable"))
            finally:
                for fence in fences:
                    keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
                    if keys:
                        await authority.redis.delete(*keys)
    finally:
        restore_budget_contributions(contributions)
