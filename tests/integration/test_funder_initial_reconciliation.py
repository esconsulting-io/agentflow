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

from config import settings as config
from framework.budget.funder_delivery import fence_from_row
from framework.budget.funder_runtime import load_runtime_fence
from framework.budget.identity import TenantShardIdentity, canonical_budget_subject_key
from framework.budget.providers import tenant_budget_context
from framework.database.migration_models import PersistenceOutbox
from framework.workers import funder_recovery_worker as worker
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_cutover import cutover_stack, historical_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_incomplete_tenant_does_not_block_healthy_tenant(monkeypatch):
    from framework.database.connection import get_current_tenant, tenant_context

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    async with (
        cutover_stack(monkeypatch) as (broken, _, _, _, authority),
        cutover_stack(monkeypatch) as (healthy, _, _, _, _),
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


@pytest.mark.parametrize("historical_spend", ["0", "0.63000001"])
async def test_worker_initializes_missing_registered_policy_before_enrollment(monkeypatch, historical_spend):
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_enrollment import reconcile_missing_tenant_budget
    from framework.budget.policy import BudgetPolicyDocument
    from framework.extensions import budget_context as registry

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    template = "extension-" + uuid.uuid4().hex
    context = tenant_budget_context("budget-disposable").model_copy(update={"policy_template_id": template})
    monkeypatch.setattr(
        registry,
        "_state",
        replace(
            registry.snapshot_budget_contributions(),
            policy_template_defaults={template: BudgetPolicyDocument(monthly_cap_usd="137")},
        ),
    )
    from unittest.mock import AsyncMock

    from framework.budget import funder_enrollment

    monkeypatch.setattr(funder_enrollment, "resolve_budget_primary_context", AsyncMock(return_value=context))
    async with cutover_stack(monkeypatch) as (sessions, _, _, fixture_fence, authority):
        if historical_spend != "0":
            await historical_event(
                sessions, replace(fixture_fence, subject_key=canonical_budget_subject_key(context)), historical_spend
            )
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
    from framework.budget.funder_enrollment import reconcile_missing_tenant_budget
    from framework.budget.funder_policy_changes import deliver_due_policy_changes
    from framework.budget.policy import BudgetPolicyDocument
    from framework.budget.policy_store import append_budget_policy_version_in_session

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    async with cutover_stack(monkeypatch) as (sessions, database, _, _, authority):
        assert await reconcile_missing_tenant_budget(sessions, authority) == "initialized"
        async with database.begin() as conn:

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    importlib.import_module("migrations.versions.0214_budget_change_audit").upgrade()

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
        from framework.budget.initialization_status import inspect_budget_initialization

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
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_enrollment import reconcile_missing_tenant_budget

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    async with cutover_stack(monkeypatch) as (sessions, _, _, _, authority):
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
    from framework.billing.provider_dispatch_attempt import record_provider_dispatch_unknown
    from framework.budget import funder_rebuild
    from tests.integration.test_durable_attempt_evidence import record

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "staging")
    async with cutover_stack(monkeypatch, legacy_cutoff=False) as (sessions, database, _, fence, authority):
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
            await record(historical_attempt)
            # Reproduce terminal evidence whose usage receipt never persisted.
            async with sessions() as session:
                await session.execute(
                    sa.text("DELETE FROM persistence_outbox WHERE usage_event_key=:key"),
                    {"key": historical_attempt.usage_event_key},
                )
                await session.commit()
        # Terminal pre-contract receipts used to block activation forever. Their
        # untrusted amounts must not become spend or reset recorded history.
        async with sessions() as session:
            await session.execute(
                sa.insert(PersistenceOutbox).values(
                    handler="record_llm_usage",
                    payload={"usage_event_key": uuid.uuid4().hex, "total_cost_usd": "999"},
                    attempts=376,
                    last_error="terminal: Legacy LLM usage requires operator reconciliation",
                    next_retry_at=sa.text("'infinity'::timestamptz"),
                )
            )
            await session.commit()
            original = await session.scalar(sa.text("SELECT to_jsonb(o) FROM persistence_outbox o"))
        # Normal migration, not a separate activation/provisioning script.
        async with database.begin() as conn:

            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    importlib.import_module("migrations.versions.0227_reconciliation_recovery_role").upgrade()
                    importlib.import_module("migrations.versions.0230_archive_legacy_usage").upgrade()

            await conn.run_sync(upgrade)
            await conn.run_sync(upgrade)

            def cutoff(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    importlib.import_module("migrations.versions.0231_legacy_attempt_cutoff").upgrade()

            await conn.run_sync(cutoff)
        async with sessions() as session:
            await session.execute(sa.text("UPDATE llm_usage_events SET budget_subject_key=NULL"))
            await session.commit()
            before = await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u"))
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT source_row FROM legacy_usage_outbox_archive")) == original
            assert await session.scalar(sa.text("SELECT attempt_id FROM legacy_attempt_cutoff")) == uuid.UUID(
                str(historical_attempt.attempt_id)
            )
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


async def test_initial_reconciliation_keeps_unresolved_accounting_blocked(monkeypatch):
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_enrollment import reconcile_missing_tenant_budget
    from tests.integration.test_durable_attempt_evidence import arm

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with cutover_stack(monkeypatch) as (sessions, _, _, fence, authority):
        context = tenant_budget_context("budget-disposable")
        # Retained dispatchable legacy attempt has no terminal charge yet.
        await arm(context)
        with pytest.raises(AuthorityUnavailable, match="unresolved"):
            await reconcile_missing_tenant_budget(sessions, authority)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0


async def test_withdrawn_extension_funder_fails_closed_until_an_admin_reenrolls(monkeypatch):
    """F6: an extension that stops registering its funder must not hand the tenant a fresh core pool.

    Core used to resolve its built-in tenant context, and both the worker and
    the next chat enrolled a new $100 ``default`` funder with $0 settled: the
    extension's cap reset and spend split across funders.
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.endpoints import budget
    from framework.budget import funder_runtime
    from framework.budget.context import BudgetContext, BudgetSubject
    from framework.budget.contributed_context import resolve_budget_primary_context
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_enrollment import reconcile_missing_tenant_budget
    from framework.budget.policy import BudgetPolicyDocument
    from framework.budget.policy_store import append_budget_policy_version_in_session, ensure_budget_policy_in_session
    from framework.extensions.budget_context import (
        register_budget_policy_template_default,
        register_budget_primary_context_provider,
        restore_budget_contributions,
        snapshot_budget_contributions,
    )
    from framework.llm import litellm_service as llm
    from tests.fixtures.principals import authenticated_principal_fixture
    from tests.integration.test_funder_first_use import dispatch

    monkeypatch.setattr(config.settings, "ENVIRONMENT", f"test-{uuid.uuid4().hex}")
    monkeypatch.setattr(llm.litellm, "token_counter", lambda **_: 1000)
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
        async with cutover_stack(monkeypatch) as (sessions, database, _, _, authority):
            try:
                monkeypatch.setattr(funder_runtime, "_authority", authority)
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
                            importlib.import_module("migrations.versions.0214_budget_change_audit").upgrade()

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
                app.dependency_overrides[budget._resolve_scoped_budget_principal] = lambda: principal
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
