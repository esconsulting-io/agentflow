"""Real-PostgreSQL proof for bounded and idempotent capacity grants."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.budget.context import BudgetContext, BudgetLineageRef, BudgetSubject
from framework.budget.escrow import (
    BudgetRedisNamespace,
    PostgresCapacityGrant,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
)
from framework.budget.grant_repository import (
    activate_budget_redis_epoch_in_session,
    begin_budget_redis_recovery_in_session,
    get_active_budget_redis_epoch_in_session,
    get_budget_recovery_progress_in_session,
    issue_capacity_grants_in_session,
    load_budget_counter_fences_in_session,
    provision_budget_counters_in_session,
    retain_budget_grants_for_recovery_batch_in_session,
)
from framework.budget.grants import BudgetGrantInvariantError
from framework.budget.identity import (
    BudgetCounterSpec,
    BudgetPeriod,
    TenantShardIdentity,
    canonical_budget_subject_key,
    canonical_budget_subject_key_for,
    canonical_dimension_set_key,
    canonical_reporting_lineage_key,
)
from framework.budget.recovery import run_budget_redis_recovery
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_counter_provisioning_seeds_only_exact_execution_spend() -> None:
    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required for the real PostgreSQL budget test")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant_name = f"exact-seed-{uuid.uuid4().hex}"
    context = BudgetContext(
        provider="default",
        primarySubject=BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_name),
    )
    subject_key = canonical_budget_subject_key(context)
    now = datetime.now(timezone.utc)
    period_start = BudgetPeriod.from_instant(now).period_start
    spec = BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind="primary",
        dimension_set_key=canonical_dimension_set_key({}),
        monthly_cap_usd=Decimal("10"),
        reservation_usd=Decimal("1"),
    )
    insert_sql = sa.text(
        f"""
        INSERT INTO llm_usage_events (
            created_at, tenant_name, user_id, principal_type, provider, model_name,
            input_tokens, output_tokens, input_cost_usd, output_cost_usd,
            total_cost_usd, pricing_version, success, usage_event_key,
            {CANONICAL_USAGE_COLUMNS_SQL}
        ) VALUES (
            :created_at, :tenant_name, :user_id, 'human', 'openai', :model_name,
            1, 1, :total_cost_usd, 0,
            :total_cost_usd, :pricing_version, true, :usage_event_key,
            {CANONICAL_USAGE_VALUES_SQL}
        )
        """
    )
    exact_cost = Decimal("2.500000001")
    legacy_cost = Decimal("99.99")
    try:
        async with sessions() as session:
            exact_params = canonical_usage_params(
                tenant_name=tenant_name,
                created_at=now,
                total_cost_usd=exact_cost,
            )
            await session.execute(
                insert_sql,
                {
                    "created_at": now,
                    "tenant_name": tenant_name,
                    "user_id": f"user-{tenant_name}",
                    "model_name": "gpt-exact",
                    "total_cost_usd": exact_cost,
                    "pricing_version": "exact-v1",
                    "usage_event_key": f"exact-{tenant_name}",
                    **exact_params,
                },
            )
            constraint_definition = await session.scalar(
                sa.text(
                    """
                    SELECT pg_get_constraintdef(oid)
                    FROM pg_constraint
                    WHERE conrelid = 'llm_usage_events'::regclass
                      AND conname = 'llm_usage_events_execution_charge_envelope_check'
                    """
                )
            )
            assert constraint_definition is not None
            await session.execute(
                sa.text("ALTER TABLE llm_usage_events DROP CONSTRAINT llm_usage_events_execution_charge_envelope_check")
            )
            legacy_params = {
                **canonical_usage_params(
                    tenant_name=tenant_name,
                    created_at=now,
                    total_cost_usd=legacy_cost,
                ),
                "accounting_contract_version": 0,
                "usage_event_digest": None,
                "billable_line_items": None,
                "charge_source": None,
                "charge_currency": None,
                "charge_digest": None,
                "charge_source_reference": None,
                "installation_id": None,
                "billing_scope_id": None,
                "credential_version_id": None,
                "rate_card_id": None,
            }
            await session.execute(
                insert_sql,
                {
                    "created_at": now,
                    "tenant_name": tenant_name,
                    "user_id": f"user-{tenant_name}",
                    "model_name": "legacy-estimate",
                    "total_cost_usd": legacy_cost,
                    "pricing_version": "legacy-estimate",
                    "usage_event_key": f"legacy-{tenant_name}",
                    **legacy_params,
                },
            )
            await session.execute(
                sa.text(
                    "ALTER TABLE llm_usage_events ADD CONSTRAINT "
                    "llm_usage_events_execution_charge_envelope_check "
                    f"{constraint_definition}"
                )
            )
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))

            await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="exact-spend-test",
                policy_version=1,
                policy_digest="e" * 64,
            )
            balance = (
                await session.execute(
                    sa.text(
                        """
                        SELECT committed_cost_usd, request_count, over_limit
                        FROM budget_monthly_balances
                        WHERE period_start = :period_start AND counter_key = :counter_key
                        """
                    ),
                    {"period_start": period_start, "counter_key": spec.counter_key},
                )
            ).one()
            assert Decimal(balance.committed_cost_usd) == exact_cost
            assert balance.request_count == 2
            assert balance.over_limit is False
            await session.rollback()
    finally:
        await engine.dispose()


async def test_redis_recovery_retains_grants_in_bounded_retry_safe_batches() -> None:
    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL and BUDGET_TEST_REDIS_URL are required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    aioredis = pytest.importorskip("redis.asyncio")
    redis = aioredis.from_url(redis_url, decode_responses=True)

    # Recovery sweeps the whole database and the counts it reports are
    # sweep-wide, so balances left by earlier tests land in this test's batches.
    # Draining them first does not help: beginning a sweep makes every balance
    # stale again, including the ones just settled. This shard is serial and the
    # database is a scratch one, so the rows are cleared instead - they belong to
    # tests that have already finished asserting on them.
    async with sessions() as session:
        await session.execute(sa.text("DELETE FROM budget_capacity_grants"))
        await session.execute(sa.text("DELETE FROM budget_monthly_balances"))
        await session.commit()

    tenant_database = f"recovery_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(
        environment="test",
        tenant_database=tenant_database,
    )
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_database)
    context = BudgetContext(provider="default", primarySubject=subject)
    subject_key = canonical_budget_subject_key(context)
    empty_dimensions = canonical_dimension_set_key({})
    model_dimensions = canonical_dimension_set_key({"model": "recovery-model"})
    period_start = BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    specs = (
        BudgetCounterSpec(
            subject_key=subject_key,
            counter_kind="primary",
            dimension_set_key=empty_dimensions,
            monthly_cap_usd=Decimal("100"),
            reservation_usd=Decimal("1"),
        ),
        BudgetCounterSpec(
            subject_key=subject_key,
            counter_kind="model",
            dimension_set_key=model_dimensions,
            monthly_cap_usd=Decimal("50"),
            reservation_usd=Decimal("1"),
            dimensions=(("model", "recovery-model"),),
        ),
    )
    epoch = None
    try:
        async with sessions() as session:
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
            await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=specs,
                policy_id="recovery-test",
                policy_version=1,
                policy_digest="a" * 64,
            )
            await issue_capacity_grants_in_session(
                session,
                shard=shard,
                period_start=period_start,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter={spec.counter_key: Decimal("10") for spec in specs},
                expires_at=datetime.now(timezone.utc) + timedelta(days=35),
            )
            await session.commit()

        async with sessions() as session:
            epoch = await begin_budget_redis_recovery_in_session(session)
            still_granted = await session.scalar(
                sa.text(
                    """
                    SELECT count(*) FROM budget_monthly_balances
                    WHERE period_start = :period_start
                      AND counter_key = ANY(:counter_keys)
                      AND outstanding_granted_usd = 10
                    """
                ),
                {"period_start": period_start, "counter_keys": [spec.counter_key for spec in specs]},
            )
            assert still_granted == 2
            with pytest.raises(BudgetGrantInvariantError, match="changed before activation"):
                await activate_budget_redis_epoch_in_session(
                    session,
                    expected_epoch=epoch,
                    recovery_digest="b" * 64,
                )

            first = await retain_budget_grants_for_recovery_batch_in_session(session, limit=1)
            assert first.retained_balance_count == 1
            assert first.remaining_balance_count == 1
            await session.commit()

        async with sessions() as session:
            second = await retain_budget_grants_for_recovery_batch_in_session(session, limit=1)
            assert second.recovery_generation == first.recovery_generation
            assert second.retained_balance_count == 1
            assert second.remaining_balance_count == 0
            replay = await retain_budget_grants_for_recovery_batch_in_session(session, limit=1)
            assert replay.retained_balance_count == 0
            assert replay.remaining_balance_count == 0
            await session.commit()

        recovery = await run_budget_redis_recovery(
            session_factory=sessions,
            redis_client=redis,
            shard=shard,
            batch_size=1,
            max_batches=10,
        )
        assert recovery.activated
        assert recovery.published_namespaces == 2
        assert recovery.fenced_grants == 2
        assert recovery.reclaimed_balances == 2
        async with sessions() as session:
            progress = await get_budget_recovery_progress_in_session(session)
            assert progress.unpublished_balance_count == 0
            assert progress.stale_grant_count == 0
            assert progress.pending_event_count == 0
            assert progress.retained_balance_count == 0
            assert progress.redis_epoch == epoch

        async with sessions() as session:
            rows = (
                (
                    await session.execute(
                        sa.text(
                            """
                            SELECT outstanding_granted_usd, retained_recovery_usd
                            FROM budget_monthly_balances
                            WHERE period_start = :period_start AND counter_key = ANY(:counter_keys)
                            ORDER BY counter_key
                            """
                        ),
                        {
                            "period_start": period_start,
                            "counter_keys": [spec.counter_key for spec in specs],
                        },
                    )
                )
                .mappings()
                .all()
            )
            assert len(rows) == 2
            assert all(Decimal(row["outstanding_granted_usd"]) == Decimal("0E-8") for row in rows)
            assert all(Decimal(row["retained_recovery_usd"]) == Decimal("0E-8") for row in rows)
    finally:
        if epoch is not None:
            recovery_namespace = BudgetRedisNamespace(
                shard=shard,
                period_start=period_start,
                primary_subject_key=subject_key,
                redis_epoch=epoch,
            )
            await redis.delete(recovery_namespace.epoch_key)
        await redis.aclose()
        async with sessions() as session:
            await session.execute(
                sa.text(
                    "DELETE FROM budget_capacity_grants WHERE period_start = :period_start "
                    "AND counter_key = ANY(:counter_keys)"
                ),
                {"period_start": period_start, "counter_keys": [spec.counter_key for spec in specs]},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_monthly_balances WHERE period_start = :period_start "
                    "AND counter_key = ANY(:counter_keys)"
                ),
                {"period_start": period_start, "counter_keys": [spec.counter_key for spec in specs]},
            )
            await session.execute(
                sa.text("DELETE FROM budget_subjects WHERE subject_key = :subject_key"),
                {"subject_key": subject_key},
            )
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'recovering' WHERE singleton_id = 1"))
            await session.commit()
        await engine.dispose()


async def test_concurrent_refills_never_grant_beyond_cap_and_retry_is_idempotent() -> None:
    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required for the real PostgreSQL budget test")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tenant_database = f"budget_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(
        environment="test",
        tenant_database=tenant_database,
    )
    subject = BudgetSubject(
        provider="default",
        subjectType="tenant",
        subjectId=tenant_database,
    )
    context = BudgetContext(
        provider="default",
        primarySubject=subject,
        reportingLineage=(
            BudgetLineageRef(
                provider="default",
                subjectType="portfolio",
                subjectId="portfolio-one",
                displayName="Mutable label excluded from identity",
            ),
        ),
    )
    subject_key = canonical_budget_subject_key(context)
    lineage_key = canonical_reporting_lineage_key(context)
    lineage_subject_key = canonical_budget_subject_key_for(
        context.reporting_lineage[0],
        context_provider=context.provider,
    )
    dimension_set_key = canonical_dimension_set_key({})
    period_start = BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    spec = BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind="primary",
        dimension_set_key=dimension_set_key,
        monthly_cap_usd=Decimal("100"),
        reservation_usd=Decimal("1"),
    )
    refill_ids = (uuid.uuid4(), uuid.uuid4())
    expires_at = datetime.now(timezone.utc) + timedelta(days=35)
    try:
        async with sessions() as session:
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
            )
            version_before_read = await session.scalar(
                sa.text(
                    """
                    SELECT version FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period_start, "counter_key": spec.counter_key},
            )
            loaded = await load_budget_counter_fences_in_session(
                session,
                period_start=period_start,
                counter_specs=(spec,),
                policy_id="default",
                policy_version=1,
                policy_digest="d" * 64,
            )
            assert loaded == provisioned
            assert await get_active_budget_redis_epoch_in_session(session) > 0
            version_after_read = await session.scalar(
                sa.text(
                    """
                    SELECT version FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period_start, "counter_key": spec.counter_key},
            )
            assert version_after_read == version_before_read
            assert provisioned[0].counter_generation == 1
            lineage = (
                await session.execute(
                    sa.text(
                        """
                        SELECT lineage.lineage_document, member.provider,
                               member.subject_type, member.subject_id
                        FROM budget_reporting_lineages lineage
                        JOIN budget_reporting_lineage_members member
                          ON member.lineage_key = lineage.lineage_key
                        WHERE lineage.lineage_key = :lineage_key AND member.ordinal = 0
                        """
                    ),
                    {"lineage_key": lineage_key},
                )
            ).one()
            assert lineage.provider == "default"
            assert lineage.subject_type == "portfolio"
            assert lineage.subject_id == "portfolio-one"
            assert "displayName" not in lineage.lineage_document[0]
            await session.commit()

        async def refill(refill_id: uuid.UUID):
            async with sessions() as session:
                grants = await issue_capacity_grants_in_session(
                    session,
                    shard=shard,
                    period_start=period_start,
                    refill_id=refill_id,
                    requested_usd_by_counter={spec.counter_key: Decimal("60")},
                    expires_at=expires_at,
                )
                await session.commit()
                return grants

        grant_sets = await asyncio.gather(*(refill(refill_id) for refill_id in refill_ids))
        assert sorted(grants[0].intent.capacity_usd for grants in grant_sets) == [
            Decimal("40.00000000"),
            Decimal("60.00000000"),
        ]

        replay = await refill(refill_ids[0])
        assert replay[0].grant_id == grant_sets[0][0].grant_id
        assert replay[0].intent.proof_digest == grant_sets[0][0].intent.proof_digest

        async with sessions() as session:
            row = (
                await session.execute(
                    sa.text(
                        """
                        SELECT outstanding_granted_usd, next_grant_sequence, over_limit
                        FROM budget_monthly_balances
                        WHERE period_start = :period_start AND counter_key = :counter_key
                        """
                    ),
                    {"period_start": period_start, "counter_key": spec.counter_key},
                )
            ).one()
            assert Decimal(row.outstanding_granted_usd) == Decimal("100.00000000")
            assert int(row.next_grant_sequence) == 3
            assert not row.over_limit

            reduced = BudgetCounterSpec(
                subject_key=subject_key,
                counter_kind="primary",
                dimension_set_key=dimension_set_key,
                monthly_cap_usd=Decimal("50"),
                reservation_usd=Decimal("1"),
            )
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=(reduced,),
                policy_id="default",
                policy_version=2,
                policy_digest="e" * 64,
            )
            assert provisioned[0].counter_generation == 2
            reduced_row = (
                await session.execute(
                    sa.text(
                        """
                        SELECT outstanding_granted_usd, retained_recovery_usd, over_limit
                        FROM budget_monthly_balances
                        WHERE period_start = :period_start AND counter_key = :counter_key
                        """
                    ),
                    {"period_start": period_start, "counter_key": spec.counter_key},
                )
            ).one()
            assert Decimal(reduced_row.outstanding_granted_usd) == Decimal("0E-8")
            assert Decimal(reduced_row.retained_recovery_usd) == Decimal("100.00000000")
            assert reduced_row.over_limit
            await session.rollback()
    finally:
        async with sessions() as session:
            await session.execute(
                sa.text("DELETE FROM budget_capacity_grants WHERE period_start = :period_start AND counter_key = :key"),
                {"period_start": period_start, "key": spec.counter_key},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_monthly_balances WHERE period_start = :period_start AND counter_key = :key"
                ),
                {"period_start": period_start, "key": spec.counter_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_subjects WHERE subject_key = ANY(:keys)"),
                {"keys": [subject_key, lineage_subject_key]},
            )
            await session.execute(
                sa.text("DELETE FROM budget_reporting_lineages WHERE lineage_key = :key"),
                {"key": lineage_key},
            )
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'recovering' WHERE singleton_id = 1"))
            await session.commit()
        await engine.dispose()


async def test_idle_lent_capacity_returns_to_the_cap_and_active_capacity_does_not() -> None:
    """Capacity lent and never spent comes back; working capital stays put.

    A grant hands capacity to Redis so admission avoids a round trip, and the
    authority counts it against the cap while it is out there. Without a way
    back, a counter that goes quiet holds its remainder for the rest of the
    period - enough, on a small cap, to refuse every later request.
    """

    from framework.budget.recovery import return_idle_budget_capacity

    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL and BUDGET_TEST_REDIS_URL are required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    aioredis = pytest.importorskip("redis.asyncio")
    redis = aioredis.from_url(redis_url, decode_responses=True)

    tenant_database = f"idlecap_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(environment="test", tenant_database=tenant_database)
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_database)
    context = BudgetContext(provider="default", primarySubject=subject)
    subject_key = canonical_budget_subject_key(context)
    period_start = BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    spec = BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind="primary",
        dimension_set_key=canonical_dimension_set_key({}),
        monthly_cap_usd=Decimal("1.00"),
        reservation_usd=Decimal("0.10"),
        dimensions=(),
    )
    try:
        async with sessions() as session:
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
            await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="idle-capacity-test",
                policy_version=1,
                policy_digest="c" * 64,
            )
            epoch = await get_active_budget_redis_epoch_in_session(session)
            grants = await issue_capacity_grants_in_session(
                session,
                shard=shard,
                period_start=period_start,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter={spec.counter_key: Decimal("0.25")},
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            await session.commit()

        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=period_start,
            primary_subject_key=subject_key,
            redis_epoch=epoch,
        )
        await RedisBudgetRecoveryFence(redis).publish_epoch(
            namespace, expires_at=datetime.now(timezone.utc) + timedelta(days=1)
        )
        applier = RedisBudgetGrantApplier(redis)
        for record in grants:
            await applier.apply(
                namespace=namespace,
                grant=PostgresCapacityGrant(
                    grant_id=record.grant_id,
                    counter_key=record.intent.counter_key,
                    generation=record.intent.counter_generation,
                    grant_sequence=record.intent.grant_sequence,
                    policy_fingerprint=record.intent.policy_fingerprint,
                    amount_usd=record.intent.capacity_usd,
                    proof_digest=record.intent.proof_digest,
                    expires_at=record.intent.expires_at,
                ),
            )
        counter_generation = grants[0].intent.counter_generation

        # Recent activity is working capital, so the sweep must leave it alone.
        untouched = await return_idle_budget_capacity(
            session_factory=sessions,
            redis_client=redis,
            shard=shard,
            idle_after=timedelta(hours=1),
        )
        assert untouched.counters_returned == 0

        async with sessions() as session:
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_monthly_balances SET updated_at = now() - interval '2 hours'
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period_start, "counter_key": spec.counter_key},
            )
            await session.commit()

        returned = await return_idle_budget_capacity(
            session_factory=sessions,
            redis_client=redis,
            shard=shard,
            idle_after=timedelta(hours=1),
        )

        assert returned.counters_returned == 1
        assert returned.returned_usd == Decimal("0.25000000")
        async with sessions() as session:
            outstanding = await session.scalar(
                sa.text(
                    """
                    SELECT outstanding_granted_usd FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period_start, "counter_key": spec.counter_key},
            )
        assert Decimal(str(outstanding)) == Decimal("0.00000000")
        # Redis must not still be able to hand out what it gave back.
        capacity_key = f"{namespace.prefix}:generation:{counter_generation}:counter:{spec.counter_key}"
        assert int(await redis.get(capacity_key) or 0) == 0
    finally:
        await redis.aclose()
        await engine.dispose()


async def test_capacity_redis_no_longer_holds_stops_being_charged() -> None:
    """A drain that never finished must not strand capacity for the period.

    Redis gives capacity up before the authority is told, so an interruption
    between the two leaves the authority charged for capacity nobody can spend.
    The same shape appears when a Redis lifetime ends. With nothing in flight,
    the next sweep finds the counter empty and stops charging for it.
    """

    from framework.budget.recovery import return_idle_budget_capacity

    database_url = os.getenv("BUDGET_TEST_DATABASE_URL")
    redis_url = os.getenv("BUDGET_TEST_REDIS_URL")
    if not database_url or not redis_url:
        pytest.skip("BUDGET_TEST_DATABASE_URL and BUDGET_TEST_REDIS_URL are required")
    if database_url.startswith("postgresql://"):
        database_url = database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    aioredis = pytest.importorskip("redis.asyncio")
    redis = aioredis.from_url(redis_url, decode_responses=True)

    tenant_database = f"lostcap_{uuid.uuid4().hex}"
    shard = TenantShardIdentity.from_tenant_database(environment="test", tenant_database=tenant_database)
    subject = BudgetSubject(provider="default", subjectType="tenant", subjectId=tenant_database)
    context = BudgetContext(provider="default", primarySubject=subject)
    subject_key = canonical_budget_subject_key(context)
    period_start = BudgetPeriod.from_instant(datetime.now(timezone.utc)).period_start
    spec = BudgetCounterSpec(
        subject_key=subject_key,
        counter_kind="primary",
        dimension_set_key=canonical_dimension_set_key({}),
        monthly_cap_usd=Decimal("1.00"),
        reservation_usd=Decimal("0.10"),
        dimensions=(),
    )
    try:
        async with sessions() as session:
            await session.execute(sa.text("UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1"))
            await provision_budget_counters_in_session(
                session,
                period_start=period_start,
                budget_context=context,
                counter_specs=(spec,),
                policy_id="lost-capacity-test",
                policy_version=1,
                policy_digest="d" * 64,
            )
            epoch = await get_active_budget_redis_epoch_in_session(session)
            grants = await issue_capacity_grants_in_session(
                session,
                shard=shard,
                period_start=period_start,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter={spec.counter_key: Decimal("0.25")},
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            )
            # The authority is charged for the grant, and Redis is never told -
            # standing in for a drain or a lifetime that ended before it landed.
            await session.execute(
                sa.text(
                    """
                    UPDATE budget_monthly_balances
                    SET updated_at = now() - interval '2 hours'
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period_start, "counter_key": spec.counter_key},
            )
            await session.commit()
        assert grants

        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=period_start,
            primary_subject_key=subject_key,
            redis_epoch=epoch,
        )
        await RedisBudgetRecoveryFence(redis).publish_epoch(
            namespace, expires_at=datetime.now(timezone.utc) + timedelta(days=1)
        )
        generation_key = f"{namespace.prefix}:counter:{spec.counter_key}:generation"
        await redis.set(generation_key, f"{grants[0].intent.counter_generation}:{grants[0].intent.policy_fingerprint}")

        returned = await return_idle_budget_capacity(
            session_factory=sessions,
            redis_client=redis,
            shard=shard,
            idle_after=timedelta(hours=1),
        )

        assert returned.counters_returned == 1
        assert returned.returned_usd == Decimal("0.25000000")
        async with sessions() as session:
            outstanding = await session.scalar(
                sa.text(
                    """
                    SELECT outstanding_granted_usd FROM budget_monthly_balances
                    WHERE period_start = :period_start AND counter_key = :counter_key
                    """
                ),
                {"period_start": period_start, "counter_key": spec.counter_key},
            )
        assert Decimal(str(outstanding)) == Decimal("0.00000000")
    finally:
        await redis.aclose()
        await engine.dispose()
