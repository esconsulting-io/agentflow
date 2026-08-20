"""Opt-in real PostgreSQL/Redis budget lifecycle scale gate.

Run the small developer profile through ``make test-budget-lab``. The release
profile is intentionally explicit because it creates 500 concurrent complete
provider-attempt lifecycles and enforces the production fallback SLOs.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import platform
import statistics
import time
import uuid

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.budget.attempts import ProviderAttemptBudgetManager
from framework.budget.context import BudgetContext, BudgetGuardrailIdentity, BudgetSubject
from framework.budget.escrow import (
    BudgetRedisNamespace,
    PostgresCapacityGrant,
    RedisBudgetGrantApplier,
    RedisBudgetRecoveryFence,
    create_budget_redis_client,
)
from framework.budget.grant_repository import (
    issue_capacity_grants_in_session,
    mark_capacity_grants_applied_in_session,
    provision_budget_counters_in_session,
)
from framework.budget.identity import BudgetPeriod, TenantShardIdentity, canonical_budget_subject_key
from framework.budget.policy import BudgetPolicyDocument
from framework.budget.policy_store import ensure_budget_policy_in_session
from framework.budget.reconciliation import fold_budget_counter_events_in_session
from framework.budget.resolution import BudgetAttemptDimensions, resolve_budget_counters
from framework.database.base import asyncpg_pgbouncer_connect_args, with_pgbouncer_dialect_args

pytestmark = [pytest.mark.performance, pytest.mark.slow, pytest.mark.asyncio]


def _percentile(samples_ms: list[float], percentile: float) -> float:
    if not samples_ms:
        raise ValueError("percentile requires samples")
    ordered = sorted(samples_ms)
    index = max(0, min(len(ordered) - 1, int((len(ordered) - 1) * percentile)))
    return ordered[index]


def _profile() -> tuple[str, str, int, int, float | None, float, float | None]:
    profile = os.getenv("BUDGET_SCALE_PROFILE")
    if not profile:
        pytest.skip("BUDGET_SCALE_PROFILE=local|release is required")
    if profile == "local":
        # The developer profile is a burst correctness/regression smoke test.
        # The release profile retains the strict steady-state fallback gates;
        # it must not be weakened to accommodate developer-machine variance.
        phase = "local"
        defaults = (50, 50, 400.0, 100.0, None)
    elif profile == "release":
        phase = os.getenv("BUDGET_SCALE_PHASE", "")
        if phase == "burst":
            defaults = (500, 500, None, 250.0, None)
        elif phase == "steady":
            defaults = (1_000, 500, 25.0, 250.0, 300.0)
        else:
            raise ValueError("release profile requires BUDGET_SCALE_PHASE=burst|steady")
    else:
        raise ValueError("BUDGET_SCALE_PROFILE must be local or release")
    operation_count = int(os.getenv("BUDGET_SCALE_OPERATIONS", defaults[0]))
    concurrency = int(os.getenv("BUDGET_SCALE_CONCURRENCY", defaults[1]))
    if operation_count <= 0 or concurrency <= 0 or concurrency > operation_count:
        raise ValueError("Budget scale operation count and concurrency must be positive and ordered")
    launch_rate = defaults[4]
    launch_rate_override = os.getenv("BUDGET_SCALE_LAUNCH_RATE")
    if launch_rate_override:
        launch_rate = float(launch_rate_override)
    if launch_rate is not None and launch_rate <= 0:
        raise ValueError("BUDGET_SCALE_LAUNCH_RATE must be positive")
    return profile, phase, operation_count, concurrency, defaults[2], defaults[3], launch_rate


def _database_url() -> str:
    value = os.getenv("BUDGET_TEST_DATABASE_URL")
    if not value:
        pytest.skip("BUDGET_TEST_DATABASE_URL is required")
    return value.replace("postgresql://", "postgresql+asyncpg://", 1)


def _redis_url() -> str:
    value = os.getenv("BUDGET_TEST_REDIS_URL")
    if not value:
        pytest.skip("BUDGET_TEST_REDIS_URL is required")
    return value


def _usage_event(*, event_key: str, tenant_name: str, created_at: datetime) -> LlmUsageOutboxPayload:
    return LlmUsageOutboxPayload(
        usage_event_key=event_key,
        created_at=created_at,
        tenant_name=tenant_name,
        user_id=None,
        principal_type="system",
        agent_id=None,
        agent_name=None,
        conversation_id=None,
        call_id=None,
        provider="local-deterministic",
        model_name="local/fixed-price",
        input_tokens=10,
        output_tokens=10,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        input_cost_usd=0,
        output_cost_usd=0.005,
        cached_cost_usd=0,
        cache_write_cost_usd=0,
        total_cost_usd=0.005,
        pricing_version="budget-lab-v1",
        pricing_basis={"source": "deterministic-local-provider"},
        duration_ms=1,
        success=True,
        error_type=None,
        metadata={},
    )


async def test_hottest_subject_complete_lifecycle_scale_gate() -> None:
    (
        profile,
        phase,
        operation_count,
        concurrency,
        pre_provider_p99_limit_ms,
        throughput_floor,
        launch_rate,
    ) = _profile()
    pool_size = int(
        os.getenv(
            "BUDGET_SCALE_POSTGRES_POOL_SIZE",
            str(min(max(concurrency, 20), 100)),
        )
    )
    if pool_size <= 0 or pool_size > 200:
        raise ValueError("BUDGET_SCALE_POSTGRES_POOL_SIZE must be between 1 and 200")
    database_url = with_pgbouncer_dialect_args(_database_url())
    engine = create_async_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=0,
        pool_timeout=2,
        pool_pre_ping=True,
        connect_args=asyncpg_pgbouncer_connect_args(True),
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redis = create_budget_redis_client(
        _redis_url(),
        max_connections=min(max(concurrency * 2, 50), 1_200),
        pool_wait_seconds=0.5,
        socket_timeout_seconds=0.25,
    )
    provider_url = os.getenv("BUDGET_FAKE_PROVIDER_URL")
    provider_client = httpx.AsyncClient(base_url=provider_url, timeout=2, trust_env=False) if provider_url else None
    suffix = uuid.uuid4().hex
    tenant_database = f"budget_scale_{suffix}"
    policy_id = f"budget-scale-{suffix}"
    shard = TenantShardIdentity.from_tenant_database(
        environment="local-scale",
        tenant_database=tenant_database,
    )
    subject = BudgetSubject(
        provider="scale",
        subjectType="tenant",
        subjectId=tenant_database,
    )
    context = BudgetContext(
        provider="scale",
        primarySubject=subject,
        policyTemplateId=policy_id,
        guardrailIdentity=BudgetGuardrailIdentity.resolved_empty(
            subject,
            source_version="budget-scale/v1",
        ),
        enabledGuardrailKinds=(),
    )
    subject_key = canonical_budget_subject_key(context)
    policy = BudgetPolicyDocument(
        monthly_cap_usd="10000",
        user_budget_enabled=False,
    )
    period = BudgetPeriod.from_instant(datetime.now(timezone.utc))
    expires_at = datetime.now(timezone.utc) + timedelta(days=2)
    dimensions = BudgetAttemptDimensions(
        requested_model="local/fixed-price",
        resolved_model="local/fixed-price",
        provider="local-deterministic",
        operation="chat_completion",
    )
    specs = resolve_budget_counters(
        budget_context=context,
        policy=policy,
        reservation_usd=Decimal("0.01"),
        attempt_dimensions=dimensions,
    )
    namespace: BudgetRedisNamespace | None = None
    balance_version_before: int | None = None
    try:
        if os.getenv("BUDGET_REQUIRE_EGRESS_DENIED") == "1":
            import socket

            with pytest.raises(OSError):
                await asyncio.to_thread(socket.create_connection, ("1.1.1.1", 443), 0.25)
        async with sessions() as session:
            active = await ensure_budget_policy_in_session(
                session,
                policy_id=policy_id,
                default_document=policy,
            )
            redis_epoch = int(
                await session.scalar(
                    sa.text(
                        "UPDATE budget_redis_state SET state = 'active' WHERE singleton_id = 1 RETURNING redis_epoch"
                    )
                )
            )
            provisioned = await provision_budget_counters_in_session(
                session,
                period_start=period.period_start,
                budget_context=context,
                counter_specs=specs,
                policy_id=active.policy_id,
                policy_version=active.version,
                policy_digest=active.digest,
            )
            grants = await issue_capacity_grants_in_session(
                session,
                shard=shard,
                period_start=period.period_start,
                refill_id=uuid.uuid4(),
                requested_usd_by_counter={spec.counter_key: Decimal("10000") for spec in specs},
                expires_at=expires_at,
            )
            await session.commit()

        namespace = BudgetRedisNamespace(
            shard=shard,
            period_start=period.period_start,
            primary_subject_key=subject_key,
            redis_epoch=redis_epoch,
        )
        await RedisBudgetRecoveryFence(redis).publish_epoch(namespace, expires_at=expires_at)
        redis_grants = tuple(
            PostgresCapacityGrant(
                grant_id=record.grant_id,
                counter_key=record.intent.counter_key,
                generation=record.intent.counter_generation,
                grant_sequence=record.intent.grant_sequence,
                policy_fingerprint=record.intent.policy_fingerprint,
                amount_usd=record.intent.capacity_usd,
                proof_digest=record.intent.proof_digest,
                expires_at=record.intent.expires_at,
            )
            for record in grants
        )
        for grant in redis_grants:
            assert await RedisBudgetGrantApplier(redis).apply(namespace=namespace, grant=grant)
        async with sessions() as session:
            await mark_capacity_grants_applied_in_session(
                session,
                grants=tuple((period.period_start, grant.grant_id) for grant in redis_grants),
            )
            balance_version_before = int(
                await session.scalar(
                    sa.text(
                        "SELECT version FROM budget_monthly_balances "
                        "WHERE period_start = :period AND counter_key = :counter_key"
                    ),
                    {"period": period.period_start, "counter_key": provisioned[0].counter_key},
                )
            )
            await session.commit()

        manager = ProviderAttemptBudgetManager(
            session_factory=sessions,
            shard=shard,
            redis_client=redis,
            refill_multiple=max(operation_count, 32),
        )
        pre_provider_ms: list[float] = []
        prepare_ms: list[float] = []
        provider_boundary_ms: list[float] = []
        lifecycle_ms: list[float] = []
        timing_records: list[dict[str, float | int]] = []
        semaphore = asyncio.Semaphore(concurrency)
        warmup_operations = 100 if phase == "steady" else 0

        async def execute_attempt(index: int, *, record_timing: bool) -> None:
            async with semaphore:
                started = time.perf_counter()
                event_key = f"budget-scale:{suffix}:{index}"
                attempt = await manager.prepare(
                    event_key=event_key,
                    budget_context=context,
                    reservation_usd=Decimal("0.01"),
                    attempt_dimensions=dimensions,
                    pricing_version="budget-lab-v1",
                )
                prepared = time.perf_counter()
                await manager.mark_provider_started(attempt)
                attempt = replace(attempt, provider_started=True)
                provider_started = time.perf_counter()
                if record_timing:
                    prepare_ms.append((prepared - started) * 1000)
                    provider_boundary_ms.append((provider_started - prepared) * 1000)
                    pre_provider_ms.append((provider_started - started) * 1000)
                    timing_records.append(
                        {
                            "index": index,
                            "launch_offset_ms": (started - wall_started) * 1000,
                            "prepare_ms": (prepared - started) * 1000,
                            "provider_boundary_ms": (provider_started - prepared) * 1000,
                            "pre_provider_ms": (provider_started - started) * 1000,
                        }
                    )
                if provider_client is None:
                    await asyncio.sleep(0)
                else:
                    response = await provider_client.post("/v1/chat/completions", json={"input": "fixed"})
                    response.raise_for_status()
                    assert response.json()["cost"]["total_usd"] == "0.00500000"
                outcome = await manager.settle(
                    attempt,
                    usage_event=_usage_event(
                        event_key=event_key,
                        tenant_name=tenant_database,
                        created_at=datetime.now(timezone.utc),
                    ),
                )
                assert outcome.usage_inserted is True
                assert outcome.redis_reconciled is True
                if record_timing:
                    lifecycle_ms.append((time.perf_counter() - started) * 1000)

        if warmup_operations:
            await asyncio.gather(
                *(execute_attempt(-(index + 1), record_timing=False) for index in range(warmup_operations))
            )

        wall_started = time.perf_counter()
        tasks: list[asyncio.Task[None]] = []
        if launch_rate is None:
            tasks = [
                asyncio.create_task(execute_attempt(index, record_timing=True)) for index in range(operation_count)
            ]
        else:
            launch_interval = 1 / launch_rate
            next_launch = wall_started
            for index in range(operation_count):
                delay = next_launch - time.perf_counter()
                if delay > 0:
                    await asyncio.sleep(delay)
                tasks.append(asyncio.create_task(execute_attempt(index, record_timing=True)))
                next_launch = max(next_launch + launch_interval, time.perf_counter())
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        wall_seconds = time.perf_counter() - wall_started
        expected_operation_count = operation_count + warmup_operations

        async with sessions() as session:
            operation_rows = int(
                await session.scalar(
                    sa.text(
                        "SELECT count(*) FROM budget_operations "
                        "WHERE period_start = :period AND subject_key = :subject_key"
                    ),
                    {"period": period.period_start, "subject_key": subject_key},
                )
            )
            usage_rows = int(
                await session.scalar(
                    sa.text("SELECT count(*) FROM llm_usage_events WHERE budget_subject_key = :subject_key"),
                    {"subject_key": subject_key},
                )
            )
            balance_version_after_attempts = int(
                await session.scalar(
                    sa.text(
                        "SELECT version FROM budget_monthly_balances "
                        "WHERE period_start = :period AND counter_key = :counter_key"
                    ),
                    {"period": period.period_start, "counter_key": provisioned[0].counter_key},
                )
            )
            folded = await fold_budget_counter_events_in_session(
                session,
                period_start=period.period_start,
                counter_keys=tuple(spec.counter_key for spec in specs),
                event_limit=expected_operation_count * 2 + len(specs),
            )
            balance = (
                await session.execute(
                    sa.text(
                        "SELECT committed_cost_usd, unsettled_reserved_usd, "
                        "outstanding_granted_usd, retained_recovery_usd "
                        "FROM budget_monthly_balances "
                        "WHERE period_start = :period AND counter_key = :counter_key"
                    ),
                    {"period": period.period_start, "counter_key": provisioned[0].counter_key},
                )
            ).one()
            await session.commit()

        throughput = operation_count / wall_seconds
        ordered_timing_records = sorted(timing_records, key=lambda item: int(item["index"]))
        timing_windows = [
            {
                "start_index": start,
                "p50_ms": statistics.median(
                    float(item["pre_provider_ms"]) for item in ordered_timing_records[start : start + 100]
                ),
                "p95_ms": _percentile(
                    [float(item["pre_provider_ms"]) for item in ordered_timing_records[start : start + 100]],
                    0.95,
                ),
                "p99_ms": _percentile(
                    [float(item["pre_provider_ms"]) for item in ordered_timing_records[start : start + 100]],
                    0.99,
                ),
            }
            for start in range(0, len(timing_records), 100)
        ]
        result = {
            "schema_version": 1,
            "profile": profile,
            "phase": phase,
            "operations": operation_count,
            "warmup_operations": warmup_operations,
            "concurrency": concurrency,
            "target_launch_rate": launch_rate,
            "slowest_pre_provider": sorted(
                timing_records,
                key=lambda item: float(item["pre_provider_ms"]),
                reverse=True,
            )[:10],
            "pre_provider_windows": timing_windows,
            "throughput_ops_per_second": throughput,
            "pre_provider_ms": {
                "p50": statistics.median(pre_provider_ms),
                "p95": _percentile(pre_provider_ms, 0.95),
                "p99": _percentile(pre_provider_ms, 0.99),
            },
            "prepare_ms": {
                "p50": statistics.median(prepare_ms),
                "p95": _percentile(prepare_ms, 0.95),
                "p99": _percentile(prepare_ms, 0.99),
            },
            "provider_boundary_ms": {
                "p50": statistics.median(provider_boundary_ms),
                "p95": _percentile(provider_boundary_ms, 0.95),
                "p99": _percentile(provider_boundary_ms, 0.99),
            },
            "lifecycle_ms": {
                "p50": statistics.median(lifecycle_ms),
                "p95": _percentile(lifecycle_ms, 0.95),
                "p99": _percentile(lifecycle_ms, 0.99),
            },
            "machine": {
                "event_loop": "asyncio-default",
                "platform": platform.platform(),
                "python": platform.python_version(),
                "postgres_pool_size": pool_size,
            },
        }
        print("BUDGET_SCALE_RESULT=" + json.dumps(result, sort_keys=True))
        result_path = os.getenv("BUDGET_SCALE_RESULT_PATH")
        if result_path:
            Path(result_path).write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

        assert operation_rows == expected_operation_count
        assert usage_rows == expected_operation_count
        assert balance_version_after_attempts == balance_version_before
        assert folded == expected_operation_count * 2
        assert Decimal(balance.committed_cost_usd) == Decimal("0.005") * expected_operation_count
        assert Decimal(balance.unsettled_reserved_usd) == Decimal("0")
        assert Decimal(balance.retained_recovery_usd) == Decimal("0")
        assert Decimal(balance.outstanding_granted_usd) == Decimal("10000") - (
            Decimal("0.005") * expected_operation_count
        )
        if pre_provider_p99_limit_ms is not None:
            assert result["pre_provider_ms"]["p99"] <= pre_provider_p99_limit_ms
        assert throughput >= throughput_floor
    finally:
        if namespace is not None:
            keys = [key async for key in redis.scan_iter(match=f"agentflow:budget:{namespace.hash_tag}:*")]
            if keys:
                await redis.delete(*keys)
        if provider_client is not None:
            await provider_client.aclose()
        await redis.aclose()
        async with sessions() as session:
            await session.execute(
                sa.text(
                    "DELETE FROM llm_usage_events WHERE budget_period_start = :period "
                    "AND budget_operation_id IN (SELECT operation_id FROM budget_operations "
                    "WHERE period_start = :period AND subject_key = :subject_key)"
                ),
                {"period": period.period_start, "subject_key": subject_key},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_counter_events WHERE period_start = :period "
                    "AND operation_id IN (SELECT operation_id FROM budget_operations "
                    "WHERE period_start = :period AND subject_key = :subject_key)"
                ),
                {"period": period.period_start, "subject_key": subject_key},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_operation_counters WHERE period_start = :period "
                    "AND operation_id IN (SELECT operation_id FROM budget_operations "
                    "WHERE period_start = :period AND subject_key = :subject_key)"
                ),
                {"period": period.period_start, "subject_key": subject_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_operations WHERE period_start = :period AND subject_key = :subject_key"),
                {"period": period.period_start, "subject_key": subject_key},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_capacity_grants WHERE period_start = :period "
                    "AND counter_key = ANY(:counter_keys)"
                ),
                {"period": period.period_start, "counter_keys": [spec.counter_key for spec in specs]},
            )
            await session.execute(
                sa.text(
                    "DELETE FROM budget_monthly_balances WHERE period_start = :period "
                    "AND counter_key = ANY(:counter_keys)"
                ),
                {"period": period.period_start, "counter_keys": [spec.counter_key for spec in specs]},
            )
            await session.execute(
                sa.text("DELETE FROM budget_subjects WHERE subject_key = :subject_key"),
                {"subject_key": subject_key},
            )
            await session.execute(
                sa.text("DELETE FROM budget_policy_active WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
            await session.execute(
                sa.text("DELETE FROM budget_policy_versions WHERE policy_id = :policy_id"),
                {"policy_id": policy_id},
            )
            await session.commit()
        await engine.dispose()
