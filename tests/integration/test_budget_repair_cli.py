"""Real operator inventory/repair on isolated schemas and dedicated Redis.

No provider calls, production stores, privilege provisioning or mocked
financial engines. Snapshots prove rejected/read-only paths do not mutate.
"""

from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal
import json
import uuid

import pytest
import sqlalchemy as sa

from config import settings as config
from framework.budget.context import BudgetContext, BudgetSubject
from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.funder_delivery import fence_from_row
from framework.budget.funder_rebuild import RebuildPending
from framework.budget.identity import canonical_budget_subject_key
from framework.budget.operator_repair import InventoryTarget, RepairRefused, inventory_budget, repair_budget
from framework.budget.providers import tenant_budget_context
from framework.database.migration_models import ScopedConfigOverrideModel
from framework.extensions.budget_context import (
    ScopedBudgetFundingDefinition,
    register_budget_primary_context_provider,
    register_scoped_budget_funding_resolver,
    restore_budget_contributions,
    snapshot_budget_contributions,
)
from framework.plugins.contracts import ScopeRef
from scripts import recover_funder_authority as cli
from tests.integration.test_durable_attempt_evidence import arm
from tests.integration.test_funder_cutover import cutover_stack, historical_event

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def operator_stack(monkeypatch):
    snapshot = snapshot_budget_contributions()
    # Own the tested composition instead of inheriting another test's providers.
    restore_budget_contributions(
        replace(
            snapshot,
            primary_context_provider=None,
            guardrail_identity_contributor=None,
            reporting_entitlement_provider=None,
            reporting_subject_label_provider=None,
            policy_template_defaults=(),
            scoped_budget_validators=(),
            scoped_budget_funding_resolvers=(),
        )
    )
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test")
    async with cutover_stack(monkeypatch) as (sessions, database, _, original, authority):
        context = tenant_budget_context("budget-disposable")
        fence = replace(original, subject_key=canonical_budget_subject_key(context))
        target = InventoryTarget("budget-disposable", "test", fence.period_start)
        try:
            yield sessions, database, context, fence, authority, target
        finally:
            async with sessions() as session:
                rows = (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().all()
            prefixes = {fence.prefix, *(fence_from_row(row).prefix for row in rows)}
            for prefix in prefixes:
                keys = [key async for key in authority.redis.scan_iter(match=f"{prefix}:*")]
                if keys:
                    await authority.redis.delete(*keys)
            restore_budget_contributions(snapshot)


async def snapshot_state(sessions, authority):
    tables = (
        "budget_policy_active",
        "budget_policy_versions",
        "funder_authorities",
        "funder_rebuild_runs",
        "funder_attempt_bindings",
        "funder_delivery_events",
        "llm_usage_events",
        "llm_usage_adjustments",
        "provider_attempt_evidence",
        "persistence_outbox",
    )
    async with sessions() as session:
        rows = {
            table: await session.scalar(
                sa.text(
                    f"SELECT coalesce(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]'::jsonb) FROM {table} t"
                )
            )
            for table in tables
        }
    keys = sorted([key async for key in authority.redis.scan_iter()])
    redis = {key: (await authority.redis.dump(key), await authority.redis.pexpiretime(key)) for key in keys}
    return rows, redis


async def test_financial_snapshot_distinguishes_expiry_changes_from_elapsed_time(monkeypatch):
    import asyncio

    async with operator_stack(monkeypatch) as (sessions, _, _, fence, authority, _):
        key = f"{fence.prefix}:qa-expiring-counter"
        await authority.redis.set(key, "retained", px=60000)
        before = await snapshot_state(sessions, authority)
        await asyncio.sleep(0.02)
        assert await snapshot_state(sessions, authority) == before
        await authority.redis.pexpireat(key, before[1][key][1] + 10000)
        assert await snapshot_state(sessions, authority) != before


async def apply(sessions, authority, target, fence, **kwargs):
    return await repair_budget(
        sessions,
        authority,
        target,
        subject=fence.subject_key,
        actor="qa-operator",
        reason="disposable target repair",
        **kwargs,
    )


async def test_empty_inventory_includes_canonical_context_and_never_initializes(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, _, _, fence, authority, target):
        async with sessions() as session:
            await session.execute(sa.text("DELETE FROM budget_policy_active"))
            await session.execute(sa.text("DELETE FROM budget_policy_versions"))
            await session.commit()
        before = await snapshot_state(sessions, authority)
        result = await inventory_budget(sessions, authority, target)
        assert len(result["contexts"]) == 1
        item = result["contexts"][0]
        assert item["subject"] == fence.subject_key
        assert item["diagnostic"]["policy_state"] == "missing"
        assert item["diagnostic"]["authority_state"] == "absent"
        assert item["diagnostic"]["live_verification"] == "not_checked"
        assert result["next_cursor"] is None
        assert result["coverage_gaps"] == ["external_accounts_not_discovered"]
        assert await snapshot_state(sessions, authority) == before


async def test_inventory_then_repair_then_repeat_preserves_saved_cap_and_charges(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        await historical_event(sessions, fence, "7.125000001")
        before = await snapshot_state(sessions, authority)
        assert not (await inventory_budget(sessions, authority, target))["contexts"][0]["diagnostic"]["ready"]
        assert await snapshot_state(sessions, authority) == before
        result = await apply(sessions, authority, target, fence, writers_quiesced=True)
        assert result["status"] == "complete" and Decimal(result["settled_usd"]) == Decimal("7.12500001")
        inventory = await inventory_budget(sessions, authority, target)
        assert inventory["contexts"][0]["diagnostic"]["ready"]
        after = await snapshot_state(sessions, authority)
        assert after[0]["llm_usage_events"] == before[0]["llm_usage_events"]
        assert after[0]["budget_policy_versions"] == before[0]["budget_policy_versions"]
        assert after[0]["funder_authorities"][0]["cap_usd"] == 100
        assert (await apply(sessions, authority, target, fence))["status"] == "no_op"
        assert await snapshot_state(sessions, authority) == after
        assert database.pool.checkedout() == 0


async def test_missing_policy_uses_saved_default_cap_without_resetting_it(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, _, _, fence, authority, target):
        async with sessions() as session:
            await session.execute(sa.text("DELETE FROM budget_policy_active"))
            await session.execute(sa.text("DELETE FROM budget_policy_versions"))
            await session.execute(
                sa.text(
                    "INSERT INTO tenant_config(id,monthly_budget_usd) VALUES('00000000-0000-0000-0000-000000000001',73)"
                )
            )
            await session.commit()
        result = await apply(sessions, authority, target, fence, writers_quiesced=True)
        assert result["status"] == "complete"
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT cap_usd FROM funder_authorities")) == 73
            assert await session.scalar(sa.text("SELECT monthly_budget_usd FROM tenant_config")) == 73
            assert await session.scalar(sa.text("SELECT count(*) FROM budget_policy_versions")) == 1


async def test_paginated_inventory_batches_sql_and_reports_unverifiable_scopes(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        async with sessions() as session:
            # Stored hashed identities alone must never become invented contexts.
            await session.execute(
                sa.text("""
                INSERT INTO funder_authorities(subject_key,period_start,tenant_name,environment,shard_key,
                  generation,policy_digest,cap_usd,status,policy_template_id)
                SELECT lpad(to_hex(i),64,'0'),:period,:tenant,'test',:shard,gen_random_uuid(),
                       :digest,100,'active','default'
                FROM generate_series(1,100) i
            """),
                {
                    "period": target.period,
                    "tenant": target.tenant,
                    "shard": target.shard.tenant_shard_key,
                    "digest": fence.policy_digest,
                },
            )
            await session.commit()
        statements = []

        def collect(_conn, _cursor, statement, _parameters, _context, _many):
            statements.append(statement)

        sa.event.listen(database.sync_engine, "before_cursor_execute", collect)
        try:
            first = await inventory_budget(sessions, authority, target, limit=1)
            one_count = len(statements)
            statements.clear()
            many = await inventory_budget(sessions, authority, target, limit=100)
            assert len(statements) == one_count == 4
        finally:
            sa.event.remove(database.sync_engine, "before_cursor_execute", collect)
        assert len(many["contexts"]) == 100 and many["next_cursor"]
        tail = await inventory_budget(sessions, authority, target, cursor=many["next_cursor"])
        subjects = [c["subject"] for c in many["contexts"] + tail["contexts"]]
        assert len(subjects) == len(set(subjects)) == 101 and subjects == sorted(subjects)
        assert first["contexts"][0]["diagnostic"] is None
        assert first["contexts"][0]["blocker"] == "context_unverifiable"
        assert tail["next_cursor"] is None


@pytest.mark.parametrize(
    "mutation",
    ["environment", "tenant", "inconsistent_policy", "wrong_shard", "retired", "unquiesced", "foreign_resume"],
)
async def test_refusal_does_not_mutate_financial_state(monkeypatch, mutation):
    async with operator_stack(monkeypatch) as (sessions, _, _, fence, authority, target):
        if mutation in {"wrong_shard", "retired", "foreign_resume"}:
            await apply(sessions, authority, target, fence, writers_quiesced=True)
        async with sessions() as session:
            if mutation == "inconsistent_policy":
                await session.execute(sa.text("DELETE FROM budget_policy_active"))
            elif mutation == "wrong_shard":
                await session.execute(sa.text("UPDATE funder_authorities SET environment='other'"))
            elif mutation == "retired":
                await session.execute(sa.text("UPDATE funder_authorities SET status='retired'"))
            await session.commit()
        before = await snapshot_state(sessions, authority)
        candidate = (
            replace(target, environment="other")
            if mutation == "environment"
            else (replace(target, tenant="other") if mutation == "tenant" else target)
        )
        with pytest.raises(RepairRefused):
            await apply(
                sessions,
                authority,
                candidate,
                fence,
                writers_quiesced=mutation != "unquiesced",
                resume_run_id=uuid.uuid4() if mutation == "foreign_resume" else None,
            )
        assert await snapshot_state(sessions, authority) == before


async def test_unresolved_provider_history_refuses_before_policy_creation(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, target):
        await arm(context)
        async with sessions() as session:
            await session.execute(sa.text("DELETE FROM budget_policy_active"))
            await session.execute(sa.text("DELETE FROM budget_policy_versions"))
            await session.commit()
        before = await snapshot_state(sessions, authority)
        with pytest.raises(AuthorityUnavailable, match="unresolved"):
            await apply(sessions, authority, target, fence, writers_quiesced=True)
        assert await snapshot_state(sessions, authority) == before


async def test_approved_exposure_recovers_expired_rebuilding_authority_without_run_id(monkeypatch):
    from framework.budget.operator_repair import historical_recovery_fence
    from tests.integration.test_historical_exposure import apply_hold, stuck_attempt

    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, target):
        await historical_event(sessions, fence, "7")
        attempt = await stuck_attempt(sessions, context, fence)
        inspected = await historical_recovery_fence(sessions, target, subject=fence.subject_key)
        assert inspected == fence
        await apply_hold(sessions, inspected, attempt)
        # Existing MT-style rebuilding state has no live owner to resume.
        result = await apply(sessions, authority, target, fence)
        assert result["status"] == "complete"
        assert Decimal(result["settled_usd"]) == Decimal("7")
        assert Decimal(result["reserved_usd"]) == Decimal("0.1")
        row = (await snapshot_state(sessions, authority))[0]["funder_authorities"][0]
        assert row["cap_usd"] == 100


async def test_cli_inventory_json_and_real_database_binding(monkeypatch, capsys):
    import os
    from types import SimpleNamespace

    from framework.database import connection

    async with operator_stack(monkeypatch) as (sessions, engine, _, _, authority, original_target):
        # The shared schema fixture normally binds budget-disposable while CI's
        # physical DB is contoso. Route this CLI test to the actual physical
        # tenant name and its owned schema; do not bypass the binding check.
        tenant = engine.url.database
        assert tenant
        target = InventoryTarget(tenant, "test", original_target.period)
        subject = canonical_budget_subject_key(tenant_budget_context(tenant))
        original_get = connection._tenant_database_registry.get_or_create

        async def bound_database(tenant_name):
            if tenant_name == tenant:
                return SimpleNamespace(async_session_factory=sessions)
            return await original_get(tenant_name)

        monkeypatch.setattr(connection._tenant_database_registry, "get_or_create", bound_database)
        monkeypatch.setattr(cli, "REDIS_URL", os.environ["BUDGET_TEST_REDIS_URL"])
        args = cli.parse_args(
            [
                "inventory",
                "--tenant",
                target.tenant,
                "--environment",
                target.environment,
                "--period",
                target.period.isoformat(),
                "--subject",
                subject,
            ]
        )
        await cli.run(args)
        result = json.loads(capsys.readouterr().out)
        assert result["schema_version"] == 1 and result["target"] == target.payload()
        assert result["contexts"][0]["diagnostic"]["reason"] == "authority_absent"
        from framework.budget.operator_repair import verify_database_binding

        with pytest.raises(RepairRefused, match="database_binding_mismatch"):
            async with connection.tenant_context("wrong-store"):
                await verify_database_binding(sessions, InventoryTarget("wrong-store", "test", target.period))


async def setup_scope(sessions, database, context):
    async with database.begin() as conn:
        await conn.run_sync(lambda sync: ScopedConfigOverrideModel.__table__.create(sync))
    ref = context.override_path[-1]
    async with sessions() as session:
        await session.execute(
            sa.insert(ScopedConfigOverrideModel).values(
                provider=ref.provider,
                scope_type=ref.scope_type,
                scope_id=ref.scope_id,
                override_document={"budget": {"cap": "25", "revision": "current"}},
            )
        )
        await session.commit()

    def definition(*, scope, document):
        return ScopedBudgetFundingDefinition(
            (context.funder_subject,), context.policy_template_id, Decimal(document["cap"])
        )

    async def primary(*, principal, tenant_name, scope_path):
        if scope_path is None:
            return tenant_budget_context(tenant_name)
        async with sessions() as session:
            row = await session.scalar(sa.text("SELECT override_document FROM scoped_config_overrides"))
        return context.model_copy(
            update={
                "allowance_override_usd": Decimal(row["budget"]["cap"]),
                "allowance_source_version": row["budget"]["revision"],
            }
        )

    register_scoped_budget_funding_resolver(context.provider, definition)
    register_budget_primary_context_provider(primary)


def scoped_context():
    scope = ScopeRef(provider="qa", scope_type="account", scope_id=uuid.uuid4().hex)
    return BudgetContext(
        provider="qa",
        funderSubject=BudgetSubject(provider="qa", subjectType="account", subjectId=scope.scope_id),
        overridePath=(scope,),
        allowanceOverrideScope=scope,
        allowanceOverrideUsd="25",
        allowanceSourceVersion="current",
    )


async def test_absent_scoped_authority_requires_verified_manifest_and_owner(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        scoped_fence = replace(fence, subject_key=canonical_budget_subject_key(context))
        before = await snapshot_state(sessions, authority)
        with pytest.raises(RepairRefused, match="context_unverifiable"):
            await apply(sessions, authority, target, scoped_fence, writers_quiesced=True)
        for invalid in (
            context.model_copy(update={"allowance_source_version": "stale"}),
            context.model_copy(update={"allowance_override_usd": Decimal("50")}),
        ):
            with pytest.raises(RepairRefused, match="stale_or_unverified_context"):
                await apply(sessions, authority, target, scoped_fence, context=invalid, writers_quiesced=True)
        assert await snapshot_state(sessions, authority) == before
        result = await apply(sessions, authority, target, scoped_fence, context=context, writers_quiesced=True)
        assert result["status"] == "complete"
        page = await inventory_budget(sessions, authority, target, subject=scoped_fence.subject_key)
        assert page["contexts"][0]["diagnostic"]["ready"]
        after = await snapshot_state(sessions, authority)
        assert (await apply(sessions, authority, target, scoped_fence))["status"] == "no_op"
        assert await snapshot_state(sessions, authority) == after


async def test_scope_drift_between_inspection_and_cutover_refuses(monkeypatch):
    from framework.budget import operator_repair

    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        scoped_fence = replace(fence, subject_key=canonical_budget_subject_key(context))
        original = operator_repair.cutover_funder

        async def drift(*args, **kwargs):
            async with sessions() as session:
                await session.execute(
                    sa.text(
                        "UPDATE scoped_config_overrides SET override_document="
                        '\'{"budget":{"cap":"30","revision":"new"}}\'::jsonb'
                    )
                )
                await session.commit()
            return await original(*args, **kwargs)

        monkeypatch.setattr(operator_repair, "cutover_funder", drift)
        with pytest.raises(AuthorityUnavailable, match="cap owner changed"):
            await apply(sessions, authority, target, scoped_fence, context=context, writers_quiesced=True)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_authorities")) == 0
            assert await session.scalar(sa.text("SELECT count(*) FROM funder_rebuild_runs")) == 0


async def test_checkpoint_resume_preserves_ownership_generation_and_charge(monkeypatch):
    from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
    from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session
    from framework.budget.funder_delivery import deliver_funder_events, enroll_funder_attempt_in_session
    from tests.integration.test_durable_attempt_evidence import record
    from tests.integration.test_funder_recovery import expire_operator_lease

    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, target):
        from framework.budget.funder_rebuild import initialize_funder

        await initialize_funder(sessions, authority, fence, actor="qa-operator", reason="clean fixture seed")
        async with sessions() as session:
            live_fence = fence_from_row(
                (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            )
        await expire_operator_lease(sessions)
        attempt = await arm(context, ceiling=Decimal("1"))
        async with sessions() as session:
            digest = await enroll_funder_attempt_in_session(
                session, tenant_id=target.tenant, attempt_id=uuid.UUID(attempt.attempt_id), fence=live_fence
            )
            await session.commit()
        await authority.reserve(live_fence, uuid.UUID(attempt.attempt_id), digest, Decimal("1"))
        await record(attempt)
        async with sessions() as session:
            payload = await session.scalar(
                sa.text("SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage'")
            )
            await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            # Dispose only this already-applied fixture receipt; the repair
            # implementation must never drain/delete accounting outbox rows.
            await session.execute(sa.text("DELETE FROM persistence_outbox WHERE handler='record_llm_usage'"))
            await session.commit()
        assert await deliver_funder_events(sessions, authority, tenant_id=target.tenant) == 1
        await expire_operator_lease(sessions)
        # Simulate Redis loss at this exact owned key, while retaining durable accounting.
        await authority.redis.delete(live_fence.state_key)
        with pytest.raises(RebuildPending) as pending:
            await apply(sessions, authority, target, live_fence, max_pages=1)
        page = await inventory_budget(sessions, authority, target, subject=live_fence.subject_key)
        assert page["contexts"][0]["resume_run_id"] == str(pending.value.run_id)
        assert page["contexts"][0]["diagnostic"]["authority_state"] == "rebuilding"
        before = await snapshot_state(sessions, authority)
        with pytest.raises(RepairRefused, match="resume_ownership"):
            await repair_budget(
                sessions,
                authority,
                target,
                subject=live_fence.subject_key,
                actor="other-operator",
                reason="cannot steal",
                resume_run_id=pending.value.run_id,
            )
        assert await snapshot_state(sessions, authority) == before
        result = await apply(sessions, authority, target, live_fence, resume_run_id=pending.value.run_id)
        assert result["status"] == "complete" and Decimal(result["settled_usd"]) == Decimal("0.25")
        after = await snapshot_state(sessions, authority)
        assert after[0]["llm_usage_events"] == before[0]["llm_usage_events"]
        assert (await apply(sessions, authority, target, live_fence))["status"] == "no_op"
        assert await snapshot_state(sessions, authority) == after


async def test_inventory_works_without_recovery_role_but_repair_refuses(monkeypatch):
    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        role = "es438_reader_" + uuid.uuid4().hex
        async with database.begin() as connection:
            schema = await connection.scalar(sa.text("SELECT current_schema()"))
            await connection.execute(sa.text(f'CREATE ROLE "{role}" NOLOGIN'))
            await connection.execute(sa.text(f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"'))
            await connection.execute(sa.text(f'GRANT SELECT ON ALL TABLES IN SCHEMA "{schema}" TO "{role}"'))

        @asynccontextmanager
        async def unprivileged_sessions():
            async with sessions() as session:
                await session.execute(sa.text(f'SET SESSION AUTHORIZATION "{role}"'))
                await session.commit()
                try:
                    yield session
                finally:
                    await session.rollback()
                    await session.execute(sa.text("RESET SESSION AUTHORIZATION"))
                    await session.commit()

        try:
            before = await snapshot_state(sessions, authority)
            inventory = await inventory_budget(unprivileged_sessions, authority, target)
            assert inventory["contexts"][0]["diagnostic"]["reason"] == "authority_absent"
            with pytest.raises(PermissionError, match="recovery role"):
                await apply(unprivileged_sessions, authority, target, fence, writers_quiesced=True)
            assert await snapshot_state(sessions, authority) == before
        finally:
            async with database.begin() as connection:
                await connection.execute(sa.text(f'DROP OWNED BY "{role}"'))
                await connection.execute(sa.text(f'DROP ROLE "{role}"'))


async def test_existing_rebuild_rechecks_owner_under_lock_before_claiming_lease(monkeypatch):
    from framework.budget import operator_repair
    from tests.integration.test_funder_recovery import expire_operator_lease

    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        scoped_fence = replace(fence, subject_key=canonical_budget_subject_key(context))
        await apply(sessions, authority, target, scoped_fence, context=context, writers_quiesced=True)
        async with sessions() as session:
            current = fence_from_row(
                (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            )
        await expire_operator_lease(sessions)
        await authority.redis.delete(current.state_key)
        before = await snapshot_state(sessions, authority)
        original = operator_repair.rebuild_funder

        async def drift(*args, **kwargs):
            async with sessions() as session:
                # The same cap with a changed source revision is stale too.
                await session.execute(
                    sa.text(
                        "UPDATE scoped_config_overrides SET override_document="
                        '\'{"budget":{"cap":"25","revision":"new"}}\'::jsonb'
                    )
                )
                await session.commit()
            return await original(*args, **kwargs)

        monkeypatch.setattr(operator_repair, "rebuild_funder", drift)
        with pytest.raises(AuthorityUnavailable, match="cap owner changed"):
            await apply(sessions, authority, target, scoped_fence)
        assert await snapshot_state(sessions, authority) == before


async def test_pending_accounting_is_not_drained_or_bypassed(monkeypatch):
    from tests.integration.test_durable_attempt_evidence import record

    async with operator_stack(monkeypatch) as (sessions, _, context, fence, authority, target):
        attempt = await arm(context)
        await record(attempt)
        from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
        from framework.billing.llm_usage_writer import insert_llm_usage_event_in_session

        async with sessions() as session:
            payload = await session.scalar(
                sa.text("SELECT payload FROM persistence_outbox WHERE handler='record_llm_usage'")
            )
            await insert_llm_usage_event_in_session(session, LlmUsageOutboxPayload.decode(payload))
            await session.commit()
        before = await snapshot_state(sessions, authority)
        with pytest.raises(RepairRefused, match="pending_accounting"):
            await apply(sessions, authority, target, fence, writers_quiesced=True)
        assert await snapshot_state(sessions, authority) == before


async def test_missing_schema_never_becomes_healthy_empty_inventory(monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    async with operator_stack(monkeypatch) as (sessions, _, _, _, authority, target):
        async with sessions() as session:
            await session.execute(sa.text("ALTER TABLE funder_authorities RENAME TO missing_authorities"))
            await session.commit()
        with pytest.raises(SQLAlchemyError):
            await inventory_budget(sessions, authority, target)
        # Restore only fixture DDL so the normal owned-prefix cleanup can run.
        async with sessions() as session:
            await session.execute(sa.text("ALTER TABLE missing_authorities RENAME TO funder_authorities"))
            await session.commit()


async def test_lost_open_reply_reports_owned_resume_and_never_republishes(monkeypatch):
    from framework.budget import funder_rebuild

    async with operator_stack(monkeypatch) as (sessions, _, _, fence, authority, target):
        original = funder_rebuild._run_script

        async def lose_open(authority_arg, script, keys, args):
            if script == funder_rebuild._OPEN:
                raise AuthorityUnavailable("injected unavailable Redis OPEN")
            await original(authority_arg, script, keys, args)

        monkeypatch.setattr(funder_rebuild, "_run_script", lose_open)
        with pytest.raises(AuthorityUnavailable, match="OPEN"):
            await apply(sessions, authority, target, fence, writers_quiesced=True)
        inventory = await inventory_budget(sessions, authority, target)
        item = inventory["contexts"][0]
        assert item["diagnostic"]["authority_state"] == "active" and not item["diagnostic"]["ready"]
        run_id = uuid.UUID(item["resume_run_id"])
        before = await snapshot_state(sessions, authority)
        monkeypatch.setattr(funder_rebuild, "_run_script", original)
        result = await apply(sessions, authority, target, fence, resume_run_id=run_id)
        assert result["status"] == "complete" and result["generation"] == item["generation"]
        after = await snapshot_state(sessions, authority)
        assert after[0]["funder_rebuild_runs"] == before[0]["funder_rebuild_runs"]
        assert after[0]["funder_authorities"] == before[0]["funder_authorities"]
        assert (await inventory_budget(sessions, authority, target))["contexts"][0]["diagnostic"]["ready"]


async def test_operator_cannot_create_work_owned_by_automatic_reconciler(monkeypatch):
    from framework.budget.funder_reconciliation import RECONCILIATION_ACTOR

    async with operator_stack(monkeypatch) as (sessions, _, _, fence, authority, target):
        before = await snapshot_state(sessions, authority)
        with pytest.raises(RepairRefused, match="reserved_worker_actor"):
            await repair_budget(
                sessions,
                authority,
                target,
                subject=fence.subject_key,
                actor=RECONCILIATION_ACTOR,
                reason="cannot transfer ownership",
                writers_quiesced=True,
            )
        assert await snapshot_state(sessions, authority) == before


@pytest.mark.parametrize("budget", [[], "malformed", None, {"cap": []}, {}])
async def test_malformed_saved_owner_is_a_blocker_not_an_inventory_crash(monkeypatch, budget):
    async with operator_stack(monkeypatch) as (sessions, database, _, fence, authority, target):
        context = scoped_context()
        await setup_scope(sessions, database, context)
        scoped_fence = replace(fence, subject_key=canonical_budget_subject_key(context))
        await apply(sessions, authority, target, scoped_fence, context=context, writers_quiesced=True)
        async with sessions() as session:
            await session.execute(sa.update(ScopedConfigOverrideModel).values(override_document={"budget": budget}))
            await session.commit()
        before = await snapshot_state(sessions, authority)
        result = await inventory_budget(sessions, authority, target, subject=scoped_fence.subject_key)
        assert result["contexts"][0]["diagnostic"] is None
        assert result["contexts"][0]["blocker"] == "context_unverifiable"
        assert "unverifiable_local_contexts" in result["coverage_gaps"]
        with pytest.raises(RepairRefused, match="context_unverifiable"):
            await apply(sessions, authority, target, scoped_fence)
        assert await snapshot_state(sessions, authority) == before
