"""Bounded local accounting probe, not an end-to-end production capacity SLO.

Uses real PostgreSQL, synthetic provider receipts, and an eight-connection pool.
Does not run providers, the general worker, or the QA database. Timing is recorded
for diagnosis, not used as a flaky wall-clock correctness assertion.
"""

import asyncio
from decimal import Decimal
import json
from time import perf_counter

import pytest
import sqlalchemy as sa

from agentflow_core.llm.billing.llm_usage_writer import insert_llm_usage_event_in_session
from agentflow_core.usage_contracts.llm_usage_outbox import LlmUsageOutboxPayload
from tests.integration.test_durable_attempt_evidence import arm, isolated_attempts, record, scope

pytestmark = [pytest.mark.performance, pytest.mark.asyncio]


@pytest.mark.parametrize("concurrency", [1, 16, 64])
@pytest.mark.parametrize("shared_pool", [True, False])
async def test_accounting_concurrency(monkeypatch, record_property, concurrency, shared_pool):
    count = 128
    async with isolated_attempts(monkeypatch, pool_size=8) as (sessions, engine):
        statements = 0

        def query(*_args):
            nonlocal statements
            statements += 1

        sa.event.listen(engine.sync_engine, "before_cursor_execute", query)
        durations = []
        slots = asyncio.Semaphore(concurrency)

        async def one(index):
            async with slots:
                start = perf_counter()
                attempt = await arm(scope(str(index), independent=not shared_pool))
                assert await record(attempt)
                async with sessions() as session:
                    payload = await session.scalar(
                        sa.text(
                            "SELECT payload FROM persistence_outbox WHERE id = "
                            "(SELECT outbox_id FROM persistence_outbox_llm_usage WHERE usage_event_key = :key)"
                        ),
                        {"key": attempt.usage_event_key},
                    )
                    event = LlmUsageOutboxPayload.decode(payload)
                    assert await insert_llm_usage_event_in_session(session, event)
                    # Redelivery must be harmless, including the new DB link.
                    assert not await insert_llm_usage_event_in_session(session, event)
                    await session.commit()
                durations.append(perf_counter() - start)

        start = perf_counter()
        await asyncio.gather(*(one(index) for index in range(count)))
        elapsed = perf_counter() - start
        sa.event.remove(engine.sync_engine, "before_cursor_execute", query)
        async with sessions() as session:
            row = (
                await session.execute(
                    sa.text(
                        "SELECT count(*), count(DISTINCT provider_attempt_id), sum(total_cost_usd) "
                        "FROM llm_usage_events"
                    )
                )
            ).one()
            assert row == (count, count, Decimal("0.25") * count)
            assert (
                await session.scalar(sa.text("SELECT count(*) FROM provider_attempt_evidence WHERE phase = 'settled'"))
                == count
            )
        assert engine.pool.checkedout() == 0
        durations.sort()
        record_property(
            "accounting_probe",
            json.dumps(
                {
                    "concurrency": concurrency,
                    "shared_pool": shared_pool,
                    "attempts": count,
                    "pool_connections": 8,
                    "seconds": elapsed,
                    "attempts_per_second": count / elapsed,
                    "p95_ms": durations[int(count * 0.95)] * 1000,
                    "sql_statements_per_attempt": statements / count,
                }
            ),
        )
