"""Recover the parked historical estimate without accepting new accounting conflicts."""

from datetime import datetime, timezone
from decimal import Decimal
import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from config import settings as config
from framework.billing.execution_charges import request_ceiling_charge
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.llm_usage_writer import LlmUsageEventConflict, insert_llm_usage_event_in_session
from framework.budget.deployment_activation import provision_deployment_recovery_role
from framework.budget.funder_admission import admit_prepared_attempt
from framework.budget.funder_delivery import deliver_funder_events, fence_from_row
from framework.budget.funder_enrollment import reconcile_missing_tenant_budget
from framework.budget.providers import tenant_budget_context
from framework.budget.user_reconciliation import reconcile_users
from framework.budget.user_redis import UserCounter
from framework.database.migration_models import LLMUsageEvent, PersistenceOutbox
from tests.integration.test_durable_attempt_evidence import (
    arm,
    isolated_attempts,
    record,
    scope,
    upgrade_opening_ledger,
)
from tests.integration.test_funder_admission import prepared
from tests.integration.test_funder_enrollment import enrollment_stack

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def upgrade(sync):
    with Operations.context(MigrationContext.configure(sync)):
        importlib.import_module("migrations.versions.0235_legacy_estimate_conflicts").upgrade()


async def seed_conflict(sessions):
    key = "llm_usage_" + uuid.uuid4().hex
    charge = request_ceiling_charge(amount=Decimal(1), reference=f"budget_reservation:{key}", dimensions={})
    queued = LlmUsageOutboxPayload.decode(
        {
            "usage_event_key": key,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "tenant_name": "budget-disposable",
            "principal_type": "system",
            "provider": "openai",
            "model_name": "openai/gpt-5.4-mini",
            "input_cost_usd": "0",
            "output_cost_usd": "0",
            "cached_cost_usd": "0",
            "cache_write_cost_usd": "0",
            "total_cost_usd": "1",
            "pricing_version": "historical-ceiling",
            "pricing_basis": {"pricing_source": "budget_reservation_ceiling", "cost_source": "reservation_basis"},
            "success": False,
            "error_type": "ProviderDispatchAttemptStale",
            "metadata": {"provider_dispatch_phase": "dispatchable"},
            "accounting_contract_version": 1,
            "billable_line_items": [line.to_payload() for line in charge.lines],
            "charge_source": charge.source,
            "charge_currency": "USD",
            "charge_source_reference": charge.source_reference,
            "charge_digest": charge.digest,
            "installation_id": "qa",
            "billing_scope_id": "qa",
            "credential_version_id": "qa",
        }
    )
    async with sessions() as session:
        # Imported pre-attempt ledger history; no retained attempt exists.
        await session.execute(
            sa.insert(LLMUsageEvent).values(
                usage_event_key=key,
                tenant_name=queued.tenant_name,
                principal_type="system",
                provider=queued.provider,
                model_name=queued.model_name,
                pricing_version="historical",
                success=False,
                total_cost_usd=0,
                accounting_contract_version=1,
                usage_event_digest="a" * 64,
            )
        )
        await session.commit()
    # Exercise the real writer: this is not an ordinary idempotent replay.
    async with sessions() as session:
        with pytest.raises(LlmUsageEventConflict, match="already bound"):
            await insert_llm_usage_event_in_session(session, queued)
        await session.rollback()
        row_id = await session.scalar(
            sa.insert(PersistenceOutbox)
            .values(
                handler="record_llm_usage",
                payload=queued.to_payload(),
                usage_event_key=key,
                usage_tenant_name=queued.tenant_name,
                attempts=1,
                last_error=f"terminal: usage_event_key '{key}' is already bound to another outcome",
                next_retry_at=sa.text("'infinity'::timestamptz"),
            )
            .returning(PersistenceOutbox.id)
        )
        await session.commit()
    return row_id, key


async def test_parked_estimate_no_longer_blocks_enrollment_and_saved_outcome_is_unchanged(monkeypatch):
    monkeypatch.setattr(config.settings, "ENVIRONMENT", "test-" + uuid.uuid4().hex)
    async with enrollment_stack(monkeypatch, opening_ledger=False) as (sessions, database, _, _, authority):
        await provision_deployment_recovery_role(sessions)
        row_id, _ = await seed_conflict(sessions)
        async with sessions() as session:
            before = await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u"))
            original = await session.scalar(sa.text("SELECT to_jsonb(o) FROM persistence_outbox o"))
        with pytest.raises(sa.exc.DBAPIError, match="Drain the usage outbox"):
            async with database.begin() as conn:
                await conn.run_sync(upgrade_opening_ledger)
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
            await conn.run_sync(upgrade_opening_ledger)
        current = await reconcile_missing_tenant_budget(sessions, authority)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT count(*) FROM persistence_outbox")) == 0
            assert await session.scalar(sa.text("SELECT to_jsonb(u) FROM llm_usage_events u")) == before
            archive = (
                (await session.execute(sa.text("SELECT * FROM legacy_estimate_conflict_archive"))).mappings().one()
            )
            assert archive["id"] == row_id
            assert archive["source_row"] == original
            assert archive["durable_row"] == before
            assert await session.scalar(sa.text("SELECT status FROM funder_authorities")) == "active"
            fence = fence_from_row(
                (await session.execute(sa.text("SELECT * FROM funder_authorities"))).mappings().one()
            )
        assert current == "initialized"
        assert await reconcile_missing_tenant_budget(sessions, authority) == "existing"
        assert (await authority.read(fence)).settled_usd == 0
        assert await reconcile_users(
            sessions,
            authority,
            tenant_id="budget-disposable",
            shard=fence.shard,
            period_start=fence.period_start,
        )
        # A subsequent paid call uses the normal hold and exactly-once settlement.
        attempt = await prepared(tenant_budget_context("budget-disposable"))
        await admit_prepared_attempt(sessions, authority, attempt, fence)
        assert (await authority.read(fence)).reserved_usd == 1
        await record(attempt)
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 1
        assert await deliver_funder_events(sessions, authority, tenant_id=attempt.tenant_id) == 0
        state = await authority.read(fence)
        assert (state.settled_usd, state.reserved_usd, state.active_attempts) == (Decimal("0.25"), 0, 0)
        keys = [key async for key in authority.redis.scan_iter(match=f"{fence.prefix}:*")]
        if keys:
            await authority.redis.delete(*keys)
        user_prefix = UserCounter(fence.shard, fence.period_start, "baseline").prefix
        user_keys = [key async for key in authority.redis.scan_iter(match=user_prefix + ":*")]
        if user_keys:
            await authority.redis.delete(*user_keys)


@pytest.mark.parametrize(
    "change",
    [
        {"charge_source": "provider_receipt"},
        {"charge_source": "rate_card"},
        {"error_type": "AnotherFailure"},
        {"success": True},
        {"accounting_contract_version": "1"},
        {"accounting_contract_version": None},
        {"charge_source_reference": "real-receipt"},
        {"charge_currency": "EUR"},
        {"metadata": {}},
        {"provider_attempt_id": "untrusted"},
        {"tenant_name": "another-tenant"},
        {"usage_event_key": "another-key"},
    ],
)
async def test_real_receipts_and_ambiguous_payloads_are_not_archived(monkeypatch, change):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        row_id, _ = await seed_conflict(sessions)
        async with sessions() as session:
            payload = await session.scalar(sa.select(PersistenceOutbox.payload))
            await session.execute(sa.update(PersistenceOutbox).values(payload={**payload, **change}))
            await session.commit()
            before = await session.scalar(sa.text("SELECT to_jsonb(o) FROM persistence_outbox o"))
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT to_jsonb(o) FROM persistence_outbox o")) == before
            assert await session.scalar(sa.text("SELECT id FROM persistence_outbox")) == row_id
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_estimate_conflict_archive")) == 0


@pytest.mark.parametrize("case", ["retryable", "other_error", "other_index_key", "other_index_tenant", "attempt"])
async def test_only_terminal_unlinked_historical_conflicts_are_selected(monkeypatch, case):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        row_id, key = await seed_conflict(sessions)
        if case == "attempt":
            attempt = await arm(scope(uuid.uuid4().hex))
            # The attempt key is immutable. Point both historical fixtures at
            # the retained key instead; existence alone must protect it.
            async with sessions() as session:
                payload = await session.scalar(sa.select(PersistenceOutbox.payload))
                payload["usage_event_key"] = attempt.usage_event_key
                payload["charge_source_reference"] = f"budget_reservation:{attempt.usage_event_key}"
                await session.execute(sa.update(LLMUsageEvent).values(usage_event_key=attempt.usage_event_key))
                await session.execute(
                    sa.update(PersistenceOutbox).values(
                        usage_event_key=attempt.usage_event_key,
                        payload=payload,
                        last_error=(
                            f"terminal: usage_event_key '{attempt.usage_event_key}' is already bound to another outcome"
                        ),
                    )
                )
                await session.commit()
        else:
            values = {
                "retryable": {"next_retry_at": datetime.now(timezone.utc)},
                "other_error": {"last_error": "terminal: unrelated failure"},
                "other_index_key": {"usage_event_key": uuid.uuid4().hex},
                "other_index_tenant": {"usage_tenant_name": "another-tenant"},
            }[case]
            async with sessions() as session:
                await session.execute(sa.update(PersistenceOutbox).values(**values))
                await session.commit()
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert (
                await session.scalar(sa.text("SELECT id FROM persistence_outbox WHERE id=:id"), {"id": row_id})
                == row_id
            )
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_estimate_conflict_archive")) == 0


@pytest.mark.parametrize("case", ["missing", "other_tenant"])
async def test_requires_matching_durable_failed_zero_outcome(monkeypatch, case):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        row_id, _ = await seed_conflict(sessions)
        async with sessions() as session:
            if case == "missing":
                await session.execute(sa.delete(LLMUsageEvent))
            else:
                await session.execute(sa.update(LLMUsageEvent).values(tenant_name="another-tenant"))
            await session.commit()
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT id FROM persistence_outbox")) == row_id
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_estimate_conflict_archive")) == 0


async def test_empty_cohort_is_not_reswept(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        row_id, _ = await seed_conflict(sessions)
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT id FROM persistence_outbox")) == row_id
            assert await session.scalar(sa.text("SELECT count(*) FROM legacy_estimate_conflict_archive")) == 0


async def test_rollback_and_reupgrade_preserve_fixed_cohort_and_audit(monkeypatch):
    async with isolated_attempts(monkeypatch) as (sessions, database):
        row_id, _ = await seed_conflict(sessions)
        with pytest.raises(RuntimeError, match="interrupted"):
            async with database.begin() as conn:
                await conn.run_sync(upgrade)
                raise RuntimeError("interrupted")
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT id FROM persistence_outbox")) == row_id
            assert await session.scalar(sa.text("SELECT to_regclass('legacy_estimate_conflict_archive')")) is None
        async with database.begin() as conn:
            await conn.run_sync(upgrade)
        later_id, _ = await seed_conflict(sessions)
        async with database.begin() as conn:

            def reupgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration = importlib.import_module("migrations.versions.0235_legacy_estimate_conflicts")
                    migration.downgrade()
                    migration.upgrade()

            await conn.run_sync(reupgrade)
        async with sessions() as session:
            assert await session.scalar(sa.text("SELECT id FROM persistence_outbox")) == later_id
            assert await session.scalar(sa.text("SELECT id FROM legacy_estimate_conflict_archive")) == row_id
            with pytest.raises(sa.exc.DBAPIError, match="append-only"):
                await session.execute(sa.text("DELETE FROM legacy_estimate_conflict_archive"))
            await session.rollback()
