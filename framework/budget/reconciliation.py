"""Bounded asynchronous reconciliation for append-only budget counter events."""

from __future__ import annotations

from datetime import date
from typing import Any

import sqlalchemy as sa

from config.settings import AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS
from framework.budget.identity import require_sha256_digest

MAX_COUNTER_RECONCILIATION_BATCH = 500
MAX_COUNTER_EVENTS_PER_FOLD = 10_000


async def fold_budget_counter_events_in_session(
    session: Any,
    *,
    period_start: date,
    counter_keys: tuple[str, ...],
    event_limit: int = 5000,
) -> int:
    """Advance bounded counter watermarks without issuing new Redis capacity."""

    if period_start.day != 1:
        raise ValueError("period_start must be the first UTC day of a month")
    if not counter_keys or len(counter_keys) > MAX_COUNTER_RECONCILIATION_BATCH:
        raise ValueError(f"counter reconciliation requires between 1 and {MAX_COUNTER_RECONCILIATION_BATCH} counters")
    ordered = tuple(sorted(counter_keys))
    if len(set(ordered)) != len(ordered):
        raise ValueError("counter reconciliation keys must be unique")
    for counter_key in ordered:
        require_sha256_digest(counter_key, field_name="counter_key")
    if event_limit <= 0 or event_limit > MAX_COUNTER_EVENTS_PER_FOLD:
        raise ValueError(f"event_limit must be between 1 and {MAX_COUNTER_EVENTS_PER_FOLD}")
    await session.execute(
        sa.text("SELECT set_config('statement_timeout', :timeout, true)"),
        {"timeout": f"{AGENTFLOW_BUDGET_STATEMENT_TIMEOUT_MS}ms"},
    )
    result = (
        (
            await session.execute(
                sa.text(
                    """
                WITH selected AS MATERIALIZED (
                    SELECT balance.period_start, balance.counter_key,
                           balance.counter_generation, balance.settlement_watermark,
                           authority.redis_epoch, balance.monthly_cap_usd,
                           balance.committed_cost_usd, balance.unsettled_reserved_usd,
                           balance.outstanding_granted_usd, balance.retained_recovery_usd,
                           balance.request_count
                    FROM budget_monthly_balances balance
                    CROSS JOIN budget_redis_state authority
                    WHERE balance.period_start = :period_start
                      AND balance.counter_key = ANY(:counter_keys)
                      AND authority.singleton_id = 1
                    ORDER BY balance.counter_key
                    FOR UPDATE
                ), pending AS MATERIALIZED (
                    SELECT event.counter_key, event.settlement_sequence,
                           event.redis_epoch, event.counter_generation,
                           event.event_kind, event.reserved_cost_usd,
                           event.actual_cost_usd, event.redis_capacity_returned,
                           selected.redis_epoch AS active_redis_epoch,
                           selected.counter_generation AS active_counter_generation
                    FROM budget_counter_events event
                    JOIN selected ON selected.period_start = event.period_start
                                 AND selected.counter_key = event.counter_key
                    WHERE event.period_start = :period_start
                      AND event.settlement_sequence > selected.settlement_watermark
                    ORDER BY event.settlement_sequence, event.counter_key
                    LIMIT :event_limit
                ), deltas AS (
                    SELECT counter_key,
                           max(settlement_sequence) AS next_watermark,
                           count(*) AS event_count,
                           count(*) FILTER (WHERE event_kind = 'settled') AS settled_requests,
                           sum(CASE WHEN event_kind = 'settled' THEN actual_cost_usd ELSE 0 END)
                               AS committed_delta,
                           sum(CASE
                               WHEN event_kind = 'reserved' THEN reserved_cost_usd
                               WHEN event_kind IN ('settled', 'released') THEN -reserved_cost_usd
                               ELSE 0
                           END) AS unsettled_delta,
                           sum(CASE
                               WHEN event_kind = 'reserved'
                                    AND redis_epoch = active_redis_epoch
                                    AND counter_generation = active_counter_generation
                                   THEN -reserved_cost_usd
                               WHEN event_kind IN ('settled', 'released')
                                    AND redis_epoch = active_redis_epoch
                                    AND counter_generation = active_counter_generation
                                   AND redis_capacity_returned
                                   THEN CASE WHEN event_kind = 'settled'
                                       THEN GREATEST(
                                           reserved_cost_usd
                                           - ceil(actual_cost_usd * 100000000) / 100000000,
                                           0
                                       )
                                       ELSE reserved_cost_usd END
                               ELSE 0
                           END) AS outstanding_delta,
                           sum(CASE
                               WHEN event_kind = 'reserved'
                                    AND (redis_epoch <> active_redis_epoch
                                         OR counter_generation <> active_counter_generation)
                                   THEN -reserved_cost_usd
                               WHEN event_kind IN ('settled', 'released')
                                    AND NOT (
                                        redis_epoch = active_redis_epoch
                                        AND counter_generation = active_counter_generation
                                        AND redis_capacity_returned
                                   )
                                   THEN CASE WHEN event_kind = 'settled'
                                       THEN GREATEST(
                                           reserved_cost_usd
                                           - ceil(actual_cost_usd * 100000000) / 100000000,
                                           0
                                       )
                                       ELSE reserved_cost_usd END
                               ELSE 0
                           END) AS retained_delta,
                           bool_and(event_kind IN ('reserved', 'settled', 'released', 'recovery_required'))
                               AS supported
                    FROM pending
                    GROUP BY counter_key
                ), updated AS (
                    UPDATE budget_monthly_balances balance
                    SET committed_cost_usd = balance.committed_cost_usd + delta.committed_delta,
                        unsettled_reserved_usd = balance.unsettled_reserved_usd + delta.unsettled_delta,
                        outstanding_granted_usd = balance.outstanding_granted_usd + delta.outstanding_delta,
                        retained_recovery_usd = balance.retained_recovery_usd + delta.retained_delta,
                        settlement_watermark = delta.next_watermark,
                        request_count = balance.request_count + delta.settled_requests,
                        over_limit = (
                            balance.committed_cost_usd + delta.committed_delta
                            + balance.unsettled_reserved_usd + delta.unsettled_delta
                            + balance.outstanding_granted_usd + delta.outstanding_delta
                            + balance.retained_recovery_usd + delta.retained_delta
                        ) > balance.monthly_cap_usd,
                        version = balance.version + 1,
                        updated_at = now()
                    FROM deltas delta
                    WHERE balance.period_start = :period_start
                      AND balance.counter_key = delta.counter_key
                      AND delta.supported
                      AND balance.committed_cost_usd + delta.committed_delta >= 0
                      AND balance.unsettled_reserved_usd + delta.unsettled_delta >= 0
                      AND balance.outstanding_granted_usd + delta.outstanding_delta >= 0
                      AND balance.retained_recovery_usd + delta.retained_delta >= 0
                    RETURNING delta.event_count
                )
                SELECT (SELECT count(*) FROM selected) AS selected_count,
                       (SELECT count(*) FROM deltas) AS delta_count,
                       COALESCE((SELECT sum(event_count) FROM deltas), 0) AS pending_events,
                       COALESCE((SELECT sum(event_count) FROM updated), 0) AS folded_events
                """
                ),
                {
                    "period_start": period_start,
                    "counter_keys": list(ordered),
                    "event_limit": event_limit,
                },
            )
        )
        .mappings()
        .one()
    )
    if int(result["selected_count"]) != len(ordered):
        raise RuntimeError("Counter reconciliation could not lock every requested balance")
    if int(result["pending_events"]) != int(result["folded_events"]):
        raise RuntimeError("Counter reconciliation encountered unsupported or non-conserving events")
    return int(result["folded_events"])


async def fold_next_budget_counter_batch_in_session(
    session: Any,
    *,
    limit: int = MAX_COUNTER_RECONCILIATION_BATCH,
) -> int:
    """Discover and fold one bounded set of counters with pending events."""

    if limit <= 0 or limit > MAX_COUNTER_RECONCILIATION_BATCH:
        raise ValueError(f"counter batch limit must be between 1 and {MAX_COUNTER_RECONCILIATION_BATCH}")
    rows = (
        (
            await session.execute(
                sa.text(
                    """
                    SELECT event.period_start, event.counter_key,
                           min(event.settlement_sequence) AS first_sequence
                    FROM budget_counter_events event
                    JOIN budget_monthly_balances balance
                      ON balance.period_start = event.period_start
                     AND balance.counter_key = event.counter_key
                    WHERE event.settlement_sequence > balance.settlement_watermark
                    GROUP BY event.period_start, event.counter_key
                    ORDER BY first_sequence, event.period_start, event.counter_key
                    LIMIT :limit
                    """
                ),
                {"limit": limit},
            )
        )
        .mappings()
        .all()
    )
    by_period: dict[date, list[str]] = {}
    for row in rows:
        by_period.setdefault(row["period_start"], []).append(str(row["counter_key"]))
    folded = 0
    for period_start, keys in sorted(by_period.items()):
        folded += await fold_budget_counter_events_in_session(
            session,
            period_start=period_start,
            counter_keys=tuple(keys),
        )
    return folded


__all__ = [
    "MAX_COUNTER_RECONCILIATION_BATCH",
    "MAX_COUNTER_EVENTS_PER_FOLD",
    "fold_budget_counter_events_in_session",
    "fold_next_budget_counter_batch_in_session",
]
